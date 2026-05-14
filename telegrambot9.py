import logging
import json
import os
import re
import asyncio
from datetime import datetime, timedelta
from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    KeyboardButton,
    BotCommand,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeChat,
)
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    CallbackQueryHandler,
    MessageHandler,
    filters,
)
import pytz

# ---------------------------------------------------------------------------
# Configurações
# ---------------------------------------------------------------------------
TOKEN                = '8664793504:AAGSmOoNCpYnf_hnmKEQN6YUbkZvUXD2E1M'
PROFISSIONAL_CHAT_ID = -1003933234189
FUSO                 = pytz.timezone('America/Sao_Paulo')
ARQUIVO_AGENDA       = 'agenda_persistente.json'
LINK_MEET            = 'https://meet.google.com/fqs-vwgg-vak'

logging.basicConfig(format='%(asctime)s - %(levelname)s - %(message)s', level=logging.INFO)

DIAS_MAPA = {
    'segunda': 0, 'terca': 1, 'quarta': 2,
    'quinta':  3, 'sexta': 4, 'sabado': 5, 'domingo': 6,
}
DIAS_NOMES = {v: k for k, v in DIAS_MAPA.items()}

ORDEM_DOM_SAB = {6: 0, 0: 1, 1: 2, 2: 3, 3: 4, 4: 5, 5: 6}
DIAS_EXIB = {
    6: "🌅 Domingo", 0: "📅 Segunda", 1: "📅 Terça",
    2: "📅 Quarta",  3: "📅 Quinta",  4: "📅 Sexta", 5: "📅 Sábado",
}

# ── NOVO: teclado persistente para clientes ──────────────────────────────────
TECLADO_CLIENTE = ReplyKeyboardMarkup(
    [[KeyboardButton("/agendar"), KeyboardButton("/cancelar")],
     [KeyboardButton("/menu")]],
    resize_keyboard=True,
    is_persistent=True,
)

# ---------------------------------------------------------------------------
# Persistência
# ---------------------------------------------------------------------------

def carregar_agenda():
    if os.path.exists(ARQUIVO_AGENDA):
        try:
            with open(ARQUIVO_AGENDA, 'r') as f:
                dados = json.load(f)
                if "agendamentos" in dados and "proximo_id" in dados:
                    # NOVO: garante a flag de notificações
                    if "notificacoes_ativas" not in dados:
                        dados["notificacoes_ativas"] = True
                    return dados
        except Exception as e:
            logging.error(f"Erro ao carregar arquivo: {e}")
    return {"proximo_id": 1, "agendamentos": {}, "notificacoes_ativas": True}


def salvar_agenda(dados):
    with open(ARQUIVO_AGENDA, 'w') as f:
        json.dump(dados, f, ensure_ascii=False, indent=2)


db = carregar_agenda()

# ---------------------------------------------------------------------------
# Funções auxiliares
# ---------------------------------------------------------------------------

def extrair_ids(string_ids: str):
    ids = []
    if '-' in string_ids:
        try:
            a, b = map(int, string_ids.split('-'))
            ids.extend(range(a, b + 1))
        except Exception:
            pass
    elif ',' in string_ids:
        try:
            ids.extend(map(int, string_ids.split(',')))
        except Exception:
            pass
    else:
        try:
            ids.append(int(string_ids))
        except Exception:
            pass
    return [str(i) for i in ids]


def checar_conflito(dia_num, horario_str, ignorar_id=None):
    novo_dt = datetime.strptime(horario_str, "%H:%M")
    for id_s, ag in db["agendamentos"].items():
        if ignorar_id and id_s == ignorar_id:
            continue
        if ag['dia_num'] == dia_num:
            existente_dt = datetime.strptime(ag['hora_real'], "%H:%M")
            if abs((novo_dt - existente_dt).total_seconds() / 60) <= 59:
                return ag
    return None


def proximo_datetime_sessao(dia_num: int, horario_str: str) -> datetime:
    agora    = datetime.now(FUSO)
    hora_obj = datetime.strptime(horario_str, "%H:%M")
    dias_ate = (dia_num - agora.weekday()) % 7
    alvo = agora.replace(
        hour=hora_obj.hour, minute=hora_obj.minute, second=0, microsecond=0
    ) + timedelta(days=dias_ate)
    if alvo <= agora:
        alvo += timedelta(days=7)
    return alvo


# ── NOVO: detecta se uma mensagem tem qualquer tipo de mídia/anexo ─────────
def _detectar_midia(message):
    """Retorna True se a mensagem contém qualquer tipo de anexo."""
    if not message:
        return False
    return any([
        getattr(message, 'photo', None),
        getattr(message, 'video', None),
        getattr(message, 'audio', None),
        getattr(message, 'voice', None),
        getattr(message, 'document', None),
        getattr(message, 'animation', None),
        getattr(message, 'sticker', None),
        getattr(message, 'video_note', None),
        getattr(message, 'poll', None),
        getattr(message, 'contact', None),
        getattr(message, 'location', None),
        getattr(message, 'dice', None),
        getattr(message, 'venue', None),
    ])

# ---------------------------------------------------------------------------
# Jobs de lembrete
# ---------------------------------------------------------------------------

def reprogramar_job(context, dados):
    id_s   = str(dados['id_sessao'])
    nome1h = id_s
    nome15 = f"15min_{id_s}"

    for job in context.job_queue.get_jobs_by_name(nome1h):
        job.schedule_removal()
    for job in context.job_queue.get_jobs_by_name(nome15):
        job.schedule_removal()

    hora_obj       = datetime.strptime(dados['hora_real'], "%H:%M")
    hora_alerta_1h = (hora_obj - timedelta(hours=1)).time()
    hora_alerta_15 = (hora_obj - timedelta(minutes=15)).time()

    context.job_queue.run_daily(
        enviar_alerta_1h,
        time=hora_alerta_1h,
        days=(dados['dia_num'],),
        data=dados,
        name=nome1h,
    )
    context.job_queue.run_daily(
        enviar_alerta_15min,
        time=hora_alerta_15,
        days=(dados['dia_num'],),
        data=dados,
        name=nome15,
    )

    agora = datetime.now(FUSO)
    if agora.weekday() == dados['dia_num']:
        hora_sessao = FUSO.localize(
            hora_obj.replace(year=agora.year, month=agora.month, day=agora.day)
        )
        diff = (hora_sessao - agora).total_seconds() / 60
        if 0 < diff <= 59:
            fb = f"fallback_{id_s}"
            for job in context.job_queue.get_jobs_by_name(fb):
                job.schedule_removal()
            context.job_queue.run_once(enviar_alerta_1h, when=10, data=dados, name=fb)
        if 0 < diff <= 15:
            fb15 = f"fallback15_{id_s}"
            for job in context.job_queue.get_jobs_by_name(fb15):
                job.schedule_removal()
            context.job_queue.run_once(enviar_alerta_15min, when=10, data=dados, name=fb15)


def agendar_remocao_temporaria(context, dados):
    nome_job = f"temp_remove_{dados['id_sessao']}"
    for job in context.job_queue.get_jobs_by_name(nome_job):
        job.schedule_removal()
    alvo    = proximo_datetime_sessao(dados['dia_num'], dados['hora_real'])
    remocao = alvo + timedelta(minutes=65)
    context.job_queue.run_once(
        _job_remover_temporario,
        when=remocao,
        data=dados,
        name=nome_job,
    )


async def _job_remover_temporario(context: ContextTypes.DEFAULT_TYPE):
    id_str = str(context.job.data['id_sessao'])
    ag     = db["agendamentos"].pop(id_str, None)
    if ag:
        salvar_agenda(db)
        logging.info(f"Agendamento temporário {id_str} removido automaticamente.")
        try:
            await context.bot.send_message(
                chat_id=PROFISSIONAL_CHAT_ID,
                text=(
                    f"🗑️ *Agendamento temporário removido automaticamente.*\n"
                    f"🆔 ID: `{id_str}` | 👤 {ag['nome_telegram']}"
                ),
                parse_mode='Markdown',
            )
        except Exception as e:
            logging.warning(f"Erro ao notificar remoção temporária: {e}")

# ---------------------------------------------------------------------------
# Handlers de alerta — checam flag global de notificações
# ---------------------------------------------------------------------------

async def enviar_alerta_1h(context: ContextTypes.DEFAULT_TYPE):
    # NOVO: bloqueio global por /off
    if not db.get("notificacoes_ativas", True):
        logging.info("Alerta 1h suprimido: notificações desativadas (/off).")
        return

    c = context.job.data
    if c.get('pular_semana'):
        id_str = str(c['id_sessao'])
        if id_str in db["agendamentos"]:
            db["agendamentos"][id_str]['pular_semana'] = False
            salvar_agenda(db)
        return

    try:
        await context.bot.send_message(
            chat_id=c['user_id'],
            text=f"⏰ *Lembrete:* Sua sessão começa em 1 hora ({c['hora_real']})!",
            parse_mode='Markdown',
        )
    except Exception as e:
        logging.warning(f"Falha ao notificar cliente {c['user_id']}: {e}")

    modalidade = c.get('modalidade', 'presencial')
    emoji_mod  = "💻" if modalidade == 'online' else "🏢"
    tag        = " ⚠️ _[Temporário]_" if c.get('temporario') else ""
    await context.bot.send_message(
        chat_id=PROFISSIONAL_CHAT_ID,
        text=(
            f"📢 *LEMBRETE: Sessão em 1 Hora*{tag}\n\n"
            f"🆔 *ID:* {c['id_sessao']}\n"
            f"👤 *Cliente:* {c['nome_telegram']}\n"
            f"📞 *Tel:* {c['tel']}\n"
            f"📅 *Dia:* {c['dia_texto'].capitalize()}\n"
            f"⏰ *Hora:* {c['hora_real']}\n"
            f"{emoji_mod} *Modalidade:* {modalidade.capitalize()}\n"
            f"💰 *Pagamento:* {c.get('pagamento', 'Pendente')}"
        ),
        parse_mode='Markdown',
    )


async def enviar_alerta_15min(context: ContextTypes.DEFAULT_TYPE):
    # NOVO: bloqueio global por /off
    if not db.get("notificacoes_ativas", True):
        logging.info("Alerta 15min suprimido: notificações desativadas (/off).")
        return

    c = context.job.data
    if c.get('pular_semana'):
        return

    modalidade = c.get('modalidade', 'presencial')
    msg_cliente = (
        f"🔗 *Link para entrar na sessão:*\n{LINK_MEET}"
        if modalidade == 'online'
        else "⏰ Faltam *15 minutos* pra sua sessão começar!"
    )
    try:
        await context.bot.send_message(
            chat_id=c['user_id'],
            text=msg_cliente,
            parse_mode='Markdown',
        )
    except Exception as e:
        logging.warning(f"Falha ao notificar cliente {c['user_id']} (15min): {e}")

    emoji_mod  = "💻" if modalidade == 'online' else "🏢"
    extra_prof = f"🔗 *Link:* {LINK_MEET}\n" if modalidade == 'online' else ""
    tag        = " ⚠️ _[Temporário]_" if c.get('temporario') else ""
    await context.bot.send_message(
        chat_id=PROFISSIONAL_CHAT_ID,
        text=(
            f"📢 *LEMBRETE: Sessão em 15 Minutos*{tag}\n\n"
            f"🆔 *ID:* {c['id_sessao']}\n"
            f"👤 *Cliente:* {c['nome_telegram']}\n"
            f"📞 *Tel:* {c['tel']}\n"
            f"📅 *Dia:* {c['dia_texto'].capitalize()}\n"
            f"⏰ *Hora:* {c['hora_real']}\n"
            f"{emoji_mod} *Modalidade:* {modalidade.capitalize()}\n"
            f"{extra_prof}"
            f"💰 *Pagamento:* {c.get('pagamento', 'Pendente')}"
        ),
        parse_mode='Markdown',
    )

# ---------------------------------------------------------------------------
# NOVO: /start — boas-vindas + teclado persistente para clientes
# ---------------------------------------------------------------------------

async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id == PROFISSIONAL_CHAT_ID:
        await update.message.reply_text(
            "👋 *Bot ativo no grupo profissional.*\n"
            "Use /menu para o painel ou /help2 para a lista de comandos.",
            parse_mode='Markdown',
        )
        return
    await update.message.reply_text(
        "👋 *Bem-vindo(a)!*\n\n"
        "Use os botões abaixo para:\n"
        "📅 */agendar* — marcar uma nova sessão\n"
        "❌ */cancelar* — cancelar uma sessão existente\n"
        "🎛️ */menu* — abrir painel interativo",
        reply_markup=TECLADO_CLIENTE,
        parse_mode='Markdown',
    )

# ---------------------------------------------------------------------------
# NOVO: /limpa — empurra o conteúdo antigo da tela
# ---------------------------------------------------------------------------

async def limpa_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != PROFISSIONAL_CHAT_ID:
        await update.message.reply_text("⛔ Sem permissão.")
        return
    # \u2800 = Braille blank (ocupa linha mas é invisível)
    blank_lines = ("\u2800\n" * 35)
    await update.message.reply_text(
        f"{blank_lines}🧹 *Tela limpa.*",
        parse_mode='Markdown',
    )

# ---------------------------------------------------------------------------
# NOVO: /desliga — encerra o bot
# ---------------------------------------------------------------------------

async def desliga_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != PROFISSIONAL_CHAT_ID:
        await update.message.reply_text("⛔ Sem permissão.")
        return
    await update.message.reply_text(
        "🔴 *Bot desligando...*\nAgenda salva em disco. Reinicie manualmente quando precisar.",
        parse_mode='Markdown',
    )
    salvar_agenda(db)

    async def _shutdown():
        await asyncio.sleep(1)
        logging.info("Bot encerrado via comando /desliga.")
        os._exit(0)

    asyncio.create_task(_shutdown())

# ---------------------------------------------------------------------------
# NOVO: /off e /on — pausa global de notificações
# ---------------------------------------------------------------------------

async def off_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != PROFISSIONAL_CHAT_ID:
        await update.message.reply_text("⛔ Sem permissão.")
        return
    db["notificacoes_ativas"] = False
    salvar_agenda(db)
    await update.message.reply_text(
        "🔕 *Notificações DESATIVADAS.*\n"
        "Clientes e profissional não receberão lembretes de 1h e 15min.\n"
        "Use `/on` para reativar.",
        parse_mode='Markdown',
    )


async def on_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != PROFISSIONAL_CHAT_ID:
        await update.message.reply_text("⛔ Sem permissão.")
        return
    db["notificacoes_ativas"] = True
    salvar_agenda(db)
    await update.message.reply_text(
        "🔔 *Notificações REATIVADAS.*\n"
        "Lembretes de 1h e 15min voltam ao normal.",
        parse_mode='Markdown',
    )

# ---------------------------------------------------------------------------
# /agendar — fluxo interativo
# ---------------------------------------------------------------------------

async def agendar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.args and context.args[0].lower() == "help":
        await update.message.reply_text(
            "📖 *Ajuda: /agendar*\n\n"
            "✅ *Modo Interativo:* Digite apenas `/agendar` e siga os botões.\n"
            "✍️ *Modo Manual:* `/agendar segunda 14:00 21999999999 online`",
            parse_mode='Markdown',
        )
        return

    if len(context.args) >= 3:
        dia_texto   = context.args[0].lower().replace("-feira", "")
        horario_str = context.args[1]
        telefone    = context.args[2]
        modalidade  = context.args[3].lower() if len(context.args) >= 4 else 'presencial'
        await finalizar_agendamento(update, context, dia_texto, horario_str, telefone, modalidade)
        return

    keyboard = [
        [InlineKeyboardButton("Segunda", callback_data="dia_segunda"),
         InlineKeyboardButton("Terça",   callback_data="dia_terca")],
        [InlineKeyboardButton("Quarta",  callback_data="dia_quarta"),
         InlineKeyboardButton("Quinta",  callback_data="dia_quinta")],
        [InlineKeyboardButton("Sexta",   callback_data="dia_sexta"),
         InlineKeyboardButton("Sábado",  callback_data="dia_sabado")],
        [InlineKeyboardButton("Domingo", callback_data="dia_domingo")],
    ]
    # NOVO: cliente recebe também o teclado persistente
    reply_kwargs = {
        'reply_markup': InlineKeyboardMarkup(keyboard),
        'parse_mode': 'Markdown',
    }
    await update.message.reply_text(
        "🗓 *Selecione o dia da semana:*",
        **reply_kwargs,
    )
    if update.effective_chat.id != PROFISSIONAL_CHAT_ID:
        # Garante que o teclado de comandos rápidos esteja visível
        try:
            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text="💡 _Use os botões fixos abaixo a qualquer momento._",
                reply_markup=TECLADO_CLIENTE,
                parse_mode='Markdown',
            )
        except Exception:
            pass


async def callback_agendar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data  = query.data

    # ── dia ──────────────────────────────────────────────────────────────────
    if data.startswith("dia_"):
        dia = data.split("_", 1)[1]
        context.user_data['temp_dia'] = dia
        horas = ["08:00","09:00","10:00","11:00",
                 "13:00","14:00","15:00","16:00",
                 "17:00","18:00","19:00","20:00"]
        keyboard = [
            [InlineKeyboardButton(h, callback_data=f"hora_{h}") for h in horas[i:i+3]]
            for i in range(0, len(horas), 3)
        ]
        await query.edit_message_text(
            f"🕒 Dia: *{dia.capitalize()}*\nEscolha o horário:",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode='Markdown',
        )

    # ── hora ─────────────────────────────────────────────────────────────────
    elif data.startswith("hora_"):
        hora = data.split("_", 1)[1]
        context.user_data['temp_hora'] = hora
        keyboard = [[
            InlineKeyboardButton("💻 Online",     callback_data="modalidade_online"),
            InlineKeyboardButton("🏢 Presencial", callback_data="modalidade_presencial"),
        ]]
        await query.edit_message_text(
            f"✅ Dia: *{context.user_data['temp_dia'].capitalize()}*\n"
            f"✅ Hora: *{hora}*\n\n📍 Como será a sessão?",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode='Markdown',
        )

    # ── modalidade ───────────────────────────────────────────────────────────
    elif data.startswith("modalidade_"):
        modalidade = data.split("_", 1)[1]
        context.user_data['temp_modalidade']    = modalidade
        context.user_data['esperando_telefone'] = True
        emoji = "💻" if modalidade == 'online' else "🏢"
        await query.edit_message_text(
            f"✅ Dia: *{context.user_data['temp_dia'].capitalize()}*\n"
            f"✅ Hora: *{context.user_data['temp_hora']}*\n"
            f"✅ Modalidade: *{emoji} {modalidade.capitalize()}*\n\n"
            f"📱 Digite seu *número de telefone* (com DDD):",
            parse_mode='Markdown',
        )

    # ── cliente escolhe agendamento para cancelar ─────────────────────────────
    elif data.startswith("meu_cancel_"):
        id_str = data.split("_")[2]
        ag     = db["agendamentos"].get(id_str)
        if not ag:
            await query.edit_message_text("⚠️ Agendamento não encontrado.")
            return

        agora      = datetime.now(FUSO)
        prox       = proximo_datetime_sessao(ag['dia_num'], ag['hora_real'])
        diff_horas = (prox - agora).total_seconds() / 3600

        if diff_horas < 24:
            horas_int = int(diff_horas)
            mins_int  = int((diff_horas % 1) * 60)
            await query.edit_message_text(
                f"⚠️ *Não é possível cancelar com menos de 24 horas de antecedência.*\n\n"
                f"Sua próxima sessão é em *{horas_int}h {mins_int}min*.\n"
                f"Para cancelar, entre em contato diretamente com o profissional.",
                parse_mode='Markdown',
            )
            return

        keyboard = [[
            InlineKeyboardButton("❌ Cancelar para sempre", callback_data=f"cancel_perm_{id_str}"),
            InlineKeyboardButton("📅 Só essa semana",       callback_data=f"cancel_semana_{id_str}"),
        ]]
        await query.edit_message_text(
            f"📋 *Agendamento selecionado:*\n"
            f"📅 {ag['dia_texto'].capitalize()} às {ag['hora_real']}\n\n"
            f"Como deseja cancelar?",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode='Markdown',
        )

    # ── cancelamento permanente ───────────────────────────────────────────────
    elif data.startswith("cancel_perm_"):
        id_str = data.split("_")[2]
        ag     = db["agendamentos"].pop(id_str, None)
        if ag:
            salvar_agenda(db)
            for job in context.job_queue.get_jobs_by_name(id_str):
                job.schedule_removal()
            for job in context.job_queue.get_jobs_by_name(f"15min_{id_str}"):
                job.schedule_removal()
            for job in context.job_queue.get_jobs_by_name(f"temp_remove_{id_str}"):
                job.schedule_removal()
            await query.edit_message_text(
                "✅ Seu agendamento foi *cancelado permanentemente*.\n"
                "Para agendar novamente, use /agendar.",
                parse_mode='Markdown',
            )
            await context.bot.send_message(
                chat_id=PROFISSIONAL_CHAT_ID,
                text=(
                    f"🚫 *Cancelamento Permanente pelo Cliente*\n"
                    f"🆔 ID: `{id_str}` | 👤 {ag['nome_telegram']}\n"
                    f"📅 {ag['dia_texto'].capitalize()} {ag['hora_real']}"
                ),
                parse_mode='Markdown',
            )
        else:
            await query.edit_message_text("⚠️ Agendamento não encontrado.")

    # ── cancelamento só essa semana ───────────────────────────────────────────
    elif data.startswith("cancel_semana_"):
        id_str = data.split("_")[2]
        ag     = db["agendamentos"].get(id_str)
        if not ag:
            await query.edit_message_text("⚠️ Agendamento não encontrado.")
            return

        db["agendamentos"][id_str]['pular_semana'] = True
        salvar_agenda(db)

        await query.edit_message_text(
            "✅ Sua sessão *desta semana* foi cancelada.\n"
            "Na semana seguinte tudo volta ao normal automaticamente. 📅",
            parse_mode='Markdown',
        )
        await context.bot.send_message(
            chat_id=PROFISSIONAL_CHAT_ID,
            text=(
                f"📅 *Cancelamento — Só Esta Semana*\n"
                f"🆔 ID: `{id_str}` | 👤 {ag['nome_telegram']}\n"
                f"📅 {ag['dia_texto'].capitalize()} {ag['hora_real']}\n"
                f"↩️ Volta semana que vem automaticamente."
            ),
            parse_mode='Markdown',
        )


async def receber_telefone(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.user_data.get('esperando_telefone'):
        telefone   = update.message.text.replace(" ", "").replace("-", "")
        dia        = context.user_data['temp_dia']
        hora       = context.user_data['temp_hora']
        modalidade = context.user_data.get('temp_modalidade', 'presencial')
        context.user_data['esperando_telefone'] = False
        await finalizar_agendamento(update, context, dia, hora, telefone, modalidade)


async def finalizar_agendamento(update, context, dia_texto, horario_str, telefone,
                                 modalidade='presencial', temporario=False):
    dia_num = DIAS_MAPA.get(dia_texto)
    if dia_num is None:
        await update.message.reply_text("❌ Dia inválido.")
        return

    conflito = checar_conflito(dia_num, horario_str)
    if conflito and not temporario:
        await update.message.reply_text("⚠️ Esse horário já está ocupado. Tente outro!")
        return

    id_atual = db["proximo_id"]
    user     = update.effective_user
    emoji    = "💻" if modalidade == 'online' else "🏢"

    dados = {
        'id_sessao':     id_atual,
        'user_id':       user.id,
        'nome_telegram': user.full_name,
        'tel':           telefone,
        'hora_real':     horario_str,
        'dia_num':       dia_num,
        'dia_texto':     dia_texto,
        'modalidade':    modalidade,
        'pagamento':     'Pendente',
        'temporario':    temporario,
        'pular_semana':  False,
    }
    db["agendamentos"][str(id_atual)] = dados
    db["proximo_id"] += 1
    salvar_agenda(db)
    reprogramar_job(context, dados)

    if temporario:
        agendar_remocao_temporaria(context, dados)
        tag_msg = "\n_⚠️ Este é um agendamento temporário — será removido após a sessão._"
    else:
        tag_msg = ""

    # NOVO: para clientes (chat privado), inclui o teclado persistente
    reply_markup = TECLADO_CLIENTE if update.effective_chat.id != PROFISSIONAL_CHAT_ID else None
    await update.message.reply_text(
        f"✅ Sessão *{emoji} {modalidade.capitalize()}* agendada com sucesso!\n"
        f"Lembretes serão enviados 1 hora e 15 minutos antes.{tag_msg}",
        parse_mode='Markdown',
        reply_markup=reply_markup,
    )
    tag_prof = " ⚠️ [TEMPORÁRIO]" if temporario else ""
    await context.bot.send_message(
        chat_id=PROFISSIONAL_CHAT_ID,
        text=(
            f"📅 *Novo Agendamento{tag_prof}*\n"
            f"🆔 ID: {id_atual}\n"
            f"👤 Nome: {user.full_name}\n"
            f"📅 Dia: {dia_texto.capitalize()}\n"
            f"⏰ Hora: {horario_str}\n"
            f"{emoji} Modalidade: {modalidade.capitalize()}\n"
            f"📞 Tel: {telefone}"
        ),
        parse_mode='Markdown',
    )

# ---------------------------------------------------------------------------
# /cancelar
# ---------------------------------------------------------------------------

async def cancelar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id

    meus = {
        id_s: ag
        for id_s, ag in db["agendamentos"].items()
        if ag['user_id'] == user_id and not ag.get('temporario')
    }

    if not meus:
        reply_markup = TECLADO_CLIENTE if update.effective_chat.id != PROFISSIONAL_CHAT_ID else None
        await update.message.reply_text(
            "📭 Você não possui agendamentos ativos.\n"
            "Use /agendar para marcar uma sessão.",
            reply_markup=reply_markup,
        )
        return

    keyboard = []
    for id_s, ag in sorted(meus.items(), key=lambda x: (
        ORDEM_DOM_SAB.get(x[1]['dia_num'], 9),
        x[1]['hora_real']
    )):
        pular = " 🚫" if ag.get('pular_semana') else ""
        label = f"📅 {ag['dia_texto'].capitalize()} {ag['hora_real']}{pular}"
        keyboard.append([InlineKeyboardButton(label, callback_data=f"meu_cancel_{id_s}")])

    await update.message.reply_text(
        "🗓 *Selecione o agendamento que deseja cancelar:*\n\n"
        "_(Cancelamentos só são permitidos com no mínimo 24h de antecedência)_",
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode='Markdown',
    )

# ---------------------------------------------------------------------------
# /list
# ---------------------------------------------------------------------------

async def listar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != PROFISSIONAL_CHAT_ID:
        return
    if not db["agendamentos"]:
        await update.message.reply_text("📭 Agenda vazia.")
        return
    if not context.args:
        return

    comando = context.args[0].lower()

    if comando == "dia" and len(context.args) > 1 and context.args[1].lower() == "horario":
        ordenados = sorted(
            db["agendamentos"].values(),
            key=lambda ag: (ORDEM_DOM_SAB.get(ag['dia_num'], 9), ag['hora_real'])
        )
        if not ordenados:
            await update.message.reply_text("📭 Agenda vazia.")
            return

        emoji_mod = {"online": "💻", "presencial": "🏢"}
        linhas    = ["📋 *Agenda Completa — Dom → Sáb · 08h → 20h*\n━━━━━━━━━━━━━━━━━━━━━━━━\n"]
        dia_atual = None

        for ag in ordenados:
            dn = ag['dia_num']
            if dn != dia_atual:
                if dia_atual is not None:
                    linhas.append("")
                linhas.append(f"*{DIAS_EXIB.get(dn, ag['dia_texto'].capitalize())}*")
                dia_atual = dn

            mod    = ag.get('modalidade', 'presencial')
            em_mod = emoji_mod.get(mod, '🏢')
            pag    = ag.get('pagamento', 'Pendente')
            em_pag = "✅" if pag and pag != "Pendente" else "⏳"
            tag    = " `[tmp]`" if ag.get('temporario') else ""
            pular  = " `[falta esta semana]`" if ag.get('pular_semana') else ""

            linhas.append(
                f"  `{ag['hora_real']}` — 🆔`{ag['id_sessao']}` "
                f"{em_mod} {ag['nome_telegram']}{tag}{pular}\n"
                f"           📞 {ag['tel']}  {em_pag} {pag}"
            )

        await update.message.reply_text("\n".join(linhas), parse_mode='Markdown')
        return

    if comando == "dia" and len(context.args) > 1:
        filtro_dia = context.args[1].lower().replace("-feira", "")
        ags = sorted(
            [ag for ag in db["agendamentos"].values() if ag['dia_texto'] == filtro_dia],
            key=lambda ag: ag['hora_real']
        )
        if not ags:
            await update.message.reply_text(f"📭 Nenhum agendamento para {filtro_dia}.")
            return
        emoji_mod = {"online": "💻", "presencial": "🏢"}
        linhas = [f"📋 *{filtro_dia.capitalize()}*\n"]
        for ag in ags:
            mod   = ag.get('modalidade', 'presencial')
            em    = emoji_mod.get(mod, '🏢')
            pag   = ag.get('pagamento', 'Pendente')
            em_pag = "✅" if pag and pag != "Pendente" else "⏳"
            tag   = " `[tmp]`" if ag.get('temporario') else ""
            pular = " `[falta]`" if ag.get('pular_semana') else ""
            linhas.append(
                f"🆔 `{ag['id_sessao']}` | `{ag['hora_real']}` "
                f"| {em} {mod.capitalize()} | {em_pag} {pag}\n"
                f"   👤 {ag['nome_telegram']}  📞 {ag['tel']}{tag}{pular}"
            )
        await update.message.reply_text("\n".join(linhas), parse_mode='Markdown')
        return

    if comando == "id" and len(context.args) > 1:
        ids_filtro = extrair_ids(context.args[1])
        emoji_mod  = {"online": "💻", "presencial": "🏢"}
        linhas     = ["📋 *Agendamentos:*\n"]
        for id_s in ids_filtro:
            ag = db["agendamentos"].get(id_s)
            if not ag:
                continue
            mod   = ag.get('modalidade', 'presencial')
            em    = emoji_mod.get(mod, '🏢')
            pag   = ag.get('pagamento', 'Pendente')
            em_pag = "✅" if pag and pag != "Pendente" else "⏳"
            tag   = " `[tmp]`" if ag.get('temporario') else ""
            pular = " `[falta]`" if ag.get('pular_semana') else ""
            linhas.append(
                f"🆔 `{id_s}` | {ag['dia_texto'].capitalize()} `{ag['hora_real']}` "
                f"| {em} {mod.capitalize()} | {em_pag} {pag}\n"
                f"   👤 {ag['nome_telegram']}  📞 {ag['tel']}{tag}{pular}"
            )
        await update.message.reply_text("\n".join(linhas), parse_mode='Markdown')
        return

    if comando == "all":
        emoji_mod = {"online": "💻", "presencial": "🏢"}
        linhas    = ["📋 *Todos os Agendamentos:*\n"]
        for id_s, ag in sorted(db["agendamentos"].items(), key=lambda x: int(x[0])):
            mod   = ag.get('modalidade', 'presencial')
            em    = emoji_mod.get(mod, '🏢')
            pag   = ag.get('pagamento', 'Pendente')
            em_pag = "✅" if pag and pag != "Pendente" else "⏳"
            tag   = " `[tmp]`" if ag.get('temporario') else ""
            pular = " `[falta]`" if ag.get('pular_semana') else ""
            linhas.append(
                f"🆔 `{id_s}` | {ag['dia_texto'].capitalize()} `{ag['hora_real']}` "
                f"| {em} {mod.capitalize()} | {em_pag} {pag}\n"
                f"   👤 {ag['nome_telegram']}  📞 {ag['tel']}{tag}{pular}"
            )
        await update.message.reply_text("\n".join(linhas), parse_mode='Markdown')

# ---------------------------------------------------------------------------
# /remove
# ---------------------------------------------------------------------------

async def remover(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != PROFISSIONAL_CHAT_ID:
        return
    if not context.args:
        return
    cmd      = context.args[0].lower()
    removidos = []

    if cmd == "all":
        db["agendamentos"] = {}
        db["proximo_id"]   = 1
        for job in context.job_queue.jobs():
            job.schedule_removal()
        salvar_agenda(db)
        await update.message.reply_text("🗑️ Tudo limpo.")
        return

    if cmd == "id" and len(context.args) > 1:
        for id_str in extrair_ids(context.args[1]):
            if id_str in db["agendamentos"]:
                del db["agendamentos"][id_str]
                for job in context.job_queue.get_jobs_by_name(id_str):
                    job.schedule_removal()
                for job in context.job_queue.get_jobs_by_name(f"15min_{id_str}"):
                    job.schedule_removal()
                for job in context.job_queue.get_jobs_by_name(f"temp_remove_{id_str}"):
                    job.schedule_removal()
                removidos.append(id_str)

    if removidos:
        salvar_agenda(db)
        await update.message.reply_text(f"🗑️ Removidos: {', '.join(removidos)}")
    else:
        await update.message.reply_text("⚠️ Nenhum ID encontrado para remover.")

# ---------------------------------------------------------------------------
# /edit
# ---------------------------------------------------------------------------

async def editar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != PROFISSIONAL_CHAT_ID:
        return
    if len(context.args) < 4:
        return
    ids_alvo       = extrair_ids(context.args[1])
    campo, valores = context.args[2].lower(), context.args[3].split(',')
    if len(valores) == 1:
        valores = valores * len(ids_alvo)

    for i, id_str in enumerate(ids_alvo):
        if id_str not in db["agendamentos"]:
            continue
        ag  = db["agendamentos"][id_str]
        val = valores[i]
        if campo == 'dia':
            ag['dia_texto'] = val.lower().replace("-feira", "")
            ag['dia_num']   = DIAS_MAPA.get(ag['dia_texto'])
        elif campo == 'horario':
            ag['hora_real'] = val
        reprogramar_job(context, ag)
        try:
            await context.bot.send_message(
                ag['user_id'],
                f"🔄 *Atualização:* Seu {campo} foi alterado para *{val}*.",
                parse_mode='Markdown',
            )
        except Exception:
            pass

    salvar_agenda(db)
    await update.message.reply_text("✅ Editado com sucesso.")

# ---------------------------------------------------------------------------
# Detecção automática de pagamento
# ---------------------------------------------------------------------------

def _tem_palavra_dinheiro(texto: str) -> bool:
    padroes = [
        r'R\$\s*[\d.,]+',
        r'\$\s*[\d.,]+',
        r'\b[\d.,]+\s*reais\b',
        r'\bpix\b',
        r'\bdinheiro\b',
        r'\btransferencia\b',
        r'\btransferência\b',
        r'\bdepósito\b',
        r'\bdeposito\b',
        r'\bpagou\b',
        r'\bpagamento\b',
        r'\bpago\b',
    ]
    texto_lower = texto.lower()
    return any(re.search(p, texto_lower) for p in padroes)


def _cruzar_agendamento(texto: str):
    telefones = [
        t for t in re.findall(r'\b\d{8,13}\b', re.sub(r'[^\d\s]', ' ', texto))
        if len(t) >= 8
    ]
    palavras = re.findall(r'\b[A-Za-zÀ-ú]{4,}\b', texto)

    matches = {}
    for id_str, ag in db["agendamentos"].items():
        nome_ag = ag['nome_telegram'].lower()
        tel_ag  = re.sub(r'\D', '', ag['tel'])

        for tel in telefones:
            tel_limpo = re.sub(r'\D', '', tel)
            if tel_limpo in tel_ag or tel_ag.endswith(tel_limpo[-8:]):
                matches[id_str] = ag
                break

        if id_str not in matches:
            for palavra in palavras:
                if palavra.lower() in nome_ag:
                    matches[id_str] = ag
                    break

    return matches


async def filtrar_pagamento_automatico(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != PROFISSIONAL_CHAT_ID:
        return

    texto = update.message.text or ""
    if not _tem_palavra_dinheiro(texto):
        return

    matches = _cruzar_agendamento(texto)

    valor_match = re.search(
        r'(R\$\s*[\d.,]+|\$\s*[\d.,]+|[\d.,]+\s*reais|pix|dinheiro|transferência|transferencia|depósito|deposito)',
        texto,
        re.IGNORECASE
    )
    valor_str = valor_match.group(1).strip().upper() if valor_match else "Pagamento recebido"

    if matches:
        for id_str, ag in matches.items():
            db["agendamentos"][id_str]["pagamento"] = f"💰 {valor_str}"
        salvar_agenda(db)

        lista = "\n".join(
            f"  🆔 `{i}` | {matches[i]['nome_telegram']} | 📞 {matches[i]['tel']}"
            for i in matches
        )
        await update.message.reply_text(
            f"💰 *Pagamento identificado e registrado!*\n"
            f"Valor/Método: *{valor_str}*\n\n"
            f"✅ Agendamentos confirmados:\n{lista}",
            parse_mode='Markdown',
        )
    else:
        await update.message.reply_text(
            f"⚠️ *Pagamento detectado ({valor_str}), mas não foi possível identificar o cliente.*\n\n"
            f"Verifique se o nome ou telefone do cliente está na mensagem.\n"
            f"Para registrar manualmente: `/filter id <ID> <método>`\n"
            f"Para remover não pagos: `/filter limpar`",
            parse_mode='Markdown',
        )

# ---------------------------------------------------------------------------
# /filter
# ---------------------------------------------------------------------------

async def filtrar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != PROFISSIONAL_CHAT_ID:
        return
    if not context.args:
        return

    subcmd = context.args[0].lower()

    if subcmd == 'limpar':
        ids_removidos = []
        for id_str in list(db["agendamentos"].keys()):
            pag = db["agendamentos"][id_str].get('pagamento', 'Pendente')
            if pag == 'Pendente' or pag == '':
                ids_removidos.append(id_str)
                for job in context.job_queue.get_jobs_by_name(id_str):
                    job.schedule_removal()
                for job in context.job_queue.get_jobs_by_name(f"15min_{id_str}"):
                    job.schedule_removal()
                del db["agendamentos"][id_str]
        salvar_agenda(db)
        if ids_removidos:
            await update.message.reply_text(
                f"🗑️ *{len(ids_removidos)} agendamento(s) sem pagamento removido(s):*\n"
                f"IDs: `{', '.join(ids_removidos)}`",
                parse_mode='Markdown',
            )
        else:
            await update.message.reply_text("✅ Nenhum agendamento pendente encontrado.")
        return

    if subcmd == 'nao_pagos':
        pendentes = {
            id_s: ag for id_s, ag in db["agendamentos"].items()
            if ag.get('pagamento', 'Pendente') == 'Pendente'
        }
        if not pendentes:
            await update.message.reply_text("✅ Todos os agendamentos têm pagamento registrado.")
            return
        linhas = [f"⏳ *Agendamentos sem pagamento ({len(pendentes)}):*\n"]
        for id_s, ag in sorted(pendentes.items(), key=lambda x: int(x[0])):
            linhas.append(
                f"🆔 `{id_s}` | {ag['dia_texto'].capitalize()} `{ag['hora_real']}` "
                f"| 👤 {ag['nome_telegram']} | 📞 {ag['tel']}"
            )
        await update.message.reply_text("\n".join(linhas), parse_mode='Markdown')
        return

    if subcmd == 'id' and len(context.args) >= 3:
        ids_alvo = extrair_ids(context.args[1])
        metodo   = "💰 " + " ".join(context.args[2:])
        atualizados = []
        for id_str in ids_alvo:
            if id_str in db["agendamentos"]:
                db["agendamentos"][id_str]["pagamento"] = metodo
                atualizados.append(id_str)
        salvar_agenda(db)
        if atualizados:
            await update.message.reply_text(
                f"💰 IDs `{', '.join(atualizados)}` atualizados para: *{metodo}*",
                parse_mode='Markdown',
            )
        else:
            await update.message.reply_text("⚠️ Nenhum ID encontrado.")
        return

    await update.message.reply_text(
        "❓ Uso:\n"
        "`/filter limpar` — Remove pendentes\n"
        "`/filter nao_pagos` — Lista pendentes\n"
        "`/filter id 1 pix` — Registra pagamento",
        parse_mode='Markdown',
    )

# ---------------------------------------------------------------------------
# /env — ATUALIZADO: agora suporta QUALQUER tipo de anexo
# Funciona de 2 formas:
#   1) Envie a mídia (foto/vídeo/áudio/etc.) com a LEGENDA contendo /env ...
#   2) Responda a uma mensagem com mídia usando /env ...
# A mídia é replicada via copy_message do Telegram.
# ---------------------------------------------------------------------------

def _parse_env_args(args: list):
    if not args:
        return None
    resultado = {'ids': None, 'texto': '', 'horario': None, 'data': None, 'dia_num': None}
    destino   = args[0].lower()

    if destino == 'full':
        resultado['ids'] = None
        idx = 1
    elif destino == 'id':
        if len(args) < 2:
            return None
        resultado['ids'] = extrair_ids(args[1])
        idx = 2
    else:
        return None

    tokens = list(args[idx:])
    mods   = {}
    i      = len(tokens) - 1

    while i >= 0:
        token = tokens[i].lower()
        if token == 'horario' and i + 1 < len(tokens):
            val = tokens[i + 1]
            if re.match(r'^\d{1,2}:\d{2}$', val):
                mods['horario'] = val
                tokens = tokens[:i] + tokens[i+2:]
                i -= 1; continue
        if token == 'data' and i + 1 < len(tokens):
            val = tokens[i + 1]
            if re.match(r'^\d{2}/\d{2}/\d{4}$', val):
                mods['data'] = val
                tokens = tokens[:i] + tokens[i+2:]
                i -= 1; continue
        if token == 'dia' and i + 1 < len(tokens):
            val = tokens[i + 1].lower().replace('-feira', '')
            if val in DIAS_MAPA:
                mods['dia_num'] = DIAS_MAPA[val]
                tokens = tokens[:i] + tokens[i+2:]
                i -= 1; continue
        i -= 1

    resultado['texto']   = ' '.join(tokens).strip()
    resultado['horario'] = mods.get('horario')
    resultado['data']    = mods.get('data')
    resultado['dia_num'] = mods.get('dia_num')
    return resultado


async def _job_env_mensagem(context: ContextTypes.DEFAULT_TYPE):
    d = context.job.data
    enviados, falhas = 0, 0
    midia = d.get('midia')

    for uid in d['user_ids']:
        try:
            if midia:
                # NOVO: copia a mensagem original (com mídia) para o destinatário
                # caption opcional sobrescreve a legenda original
                caption = d['texto'] if d['texto'] else None
                try:
                    await context.bot.copy_message(
                        chat_id=uid,
                        from_chat_id=midia['from_chat_id'],
                        message_id=midia['message_id'],
                        caption=caption,
                    )
                except Exception as e_copy:
                    # Fallback: tentar forward_message (caso copy não suporte aquele tipo)
                    logging.warning(f"copy_message falhou para {uid}: {e_copy}. Tentando forward.")
                    await context.bot.forward_message(
                        chat_id=uid,
                        from_chat_id=midia['from_chat_id'],
                        message_id=midia['message_id'],
                    )
                    if d['texto']:
                        await context.bot.send_message(chat_id=uid, text=d['texto'])
            else:
                await context.bot.send_message(chat_id=uid, text=d['texto'])
            enviados += 1
        except Exception as e:
            logging.warning(f"Falha ao enviar /env para {uid}: {e}")
            falhas += 1

    try:
        modo = "📎 com anexo" if midia else "💬 texto"
        texto_resumo = f"📝 Texto: _{d['texto']}_" if d['texto'] else "📝 Sem texto extra"
        await context.bot.send_message(
            chat_id=d.get('origem_id', PROFISSIONAL_CHAT_ID),
            text=(
                f"📨 *Mensagem /env enviada* ({modo})\n"
                f"✅ Enviados: {enviados} | ❌ Falhas: {falhas}\n"
                f"{texto_resumo}"
            ),
            parse_mode='Markdown',
        )
    except Exception:
        pass


async def env_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != PROFISSIONAL_CHAT_ID:
        await update.message.reply_text("⛔ Sem permissão.")
        return

    args = context.args
    if not args or args[0].lower() == 'help':
        await update.message.reply_text(
            "📨 *Ajuda: /env*\n\n"
            "💬 *Texto:*\n"
            "`/env id 1 texto` — imediato\n"
            "`/env full texto` — todos\n"
            "`/env id 1 texto horario 18:00` — diário nesse horário\n"
            "`/env id 1 texto data 11/05/2026` — na data\n"
            "`/env id 1 texto horario 18:00 data 12/10/2026` — data+hora\n"
            "`/env id 1 texto dia sexta` — próxima sexta\n\n"
            "📎 *Anexos (foto/vídeo/áudio/voz/documento/sticker/GIF/enquete/contato):*\n"
            "• Envie o anexo com a legenda `/env full` (ou `/env id 1`)\n"
            "• OU responda a uma mensagem com anexo usando `/env full`\n"
            "• Pode combinar com agendamento: `/env full horario 18:00`\n\n"
            "_Exemplos:_\n"
            "📷 Foto + legenda `/env full Olá pessoal!`\n"
            "🎵 Áudio + legenda `/env id 1,3`\n"
            "🎤 Voz (responder) + texto `/env full data 20/05/2026`",
            parse_mode='Markdown',
        )
        return

    # NOVO: detectar mídia — na própria mensagem ou na mensagem respondida
    source_msg = update.message
    if not _detectar_midia(source_msg):
        if update.message.reply_to_message and _detectar_midia(update.message.reply_to_message):
            source_msg = update.message.reply_to_message

    tem_midia = _detectar_midia(source_msg)

    parsed = _parse_env_args(args)
    if not parsed:
        await update.message.reply_text("❌ Sintaxe inválida. Use `/env help`.", parse_mode='Markdown')
        return

    # Permite texto vazio APENAS se houver mídia
    if not parsed['texto'] and not tem_midia:
        await update.message.reply_text(
            "❌ Forneça texto ou anexe uma mídia. Use `/env help`.",
            parse_mode='Markdown',
        )
        return

    if parsed['ids'] is None:
        user_ids = list({str(ag['user_id']) for ag in db["agendamentos"].values()})
    else:
        user_ids = [
            str(db["agendamentos"][id_s]['user_id'])
            for id_s in parsed['ids']
            if id_s in db["agendamentos"]
        ]

    if not user_ids:
        await update.message.reply_text("⚠️ Nenhum ID encontrado na agenda.")
        return

    job_data = {
        'texto':     parsed['texto'],
        'user_ids':  user_ids,
        'origem_id': update.effective_chat.id,
    }

    # NOVO: anexa info da mídia se houver
    if tem_midia:
        job_data['midia'] = {
            'from_chat_id': source_msg.chat_id,
            'message_id':   source_msg.message_id,
        }

    horario  = parsed['horario']
    data_str = parsed['data']
    dia_num  = parsed['dia_num']
    agora    = datetime.now(FUSO)

    if data_str and horario:
        try:
            dt = FUSO.localize(datetime.strptime(f"{data_str} {horario}", "%d/%m/%Y %H:%M"))
        except ValueError:
            await update.message.reply_text("❌ Data ou horário inválido.")
            return
        if dt <= agora:
            context.job_queue.run_once(_job_env_mensagem, when=2, data=job_data)
            await update.message.reply_text("⚠️ Data/hora já passou. Enviado agora.")
        else:
            context.job_queue.run_once(_job_env_mensagem, when=dt, data=job_data)
            await update.message.reply_text(
                f"✅ Agendado para *{data_str}* às *{horario}*.", parse_mode='Markdown'
            )
        return

    if data_str:
        try:
            dt = FUSO.localize(datetime.strptime(f"{data_str} 00:00", "%d/%m/%Y %H:%M"))
        except ValueError:
            await update.message.reply_text("❌ Data inválida.")
            return
        if dt <= agora:
            context.job_queue.run_once(_job_env_mensagem, when=2, data=job_data)
            await update.message.reply_text("⚠️ Data já passou. Enviado agora.")
        else:
            context.job_queue.run_once(_job_env_mensagem, when=dt, data=job_data)
            await update.message.reply_text(f"✅ Agendado para *{data_str}*.", parse_mode='Markdown')
        return

    if dia_num is not None and horario:
        try:
            hora_obj = datetime.strptime(horario, "%H:%M").time()
        except ValueError:
            await update.message.reply_text("❌ Horário inválido.")
            return
        dias_ate = (dia_num - agora.weekday()) % 7
        alvo = agora.replace(
            hour=hora_obj.hour, minute=hora_obj.minute, second=0, microsecond=0
        ) + timedelta(days=dias_ate)
        if alvo <= agora:
            alvo += timedelta(days=7)
        context.job_queue.run_once(_job_env_mensagem, when=alvo, data=job_data)
        dia_nome = DIAS_NOMES.get(dia_num, str(dia_num)).capitalize()
        await update.message.reply_text(
            f"✅ Agendado para *{dia_nome}* às *{horario}*.", parse_mode='Markdown'
        )
        return

    if dia_num is not None:
        dias_ate = (dia_num - agora.weekday()) % 7 or 7
        alvo = (agora + timedelta(days=dias_ate)).replace(hour=0, minute=0, second=0, microsecond=0)
        context.job_queue.run_once(_job_env_mensagem, when=alvo, data=job_data)
        dia_nome = DIAS_NOMES.get(dia_num, str(dia_num)).capitalize()
        await update.message.reply_text(
            f"✅ Agendado para próxima *{dia_nome}*.", parse_mode='Markdown'
        )
        return

    if horario:
        try:
            hora_obj = datetime.strptime(horario, "%H:%M")
        except ValueError:
            await update.message.reply_text("❌ Horário inválido.")
            return
        context.job_queue.run_daily(
            _job_env_mensagem,
            time=hora_obj.time(),
            data=job_data,
            name=f"env_horario_{'_'.join(user_ids)}_{horario}",
        )
        await update.message.reply_text(
            f"✅ Mensagem agendada *diariamente* às *{horario}*.", parse_mode='Markdown'
        )
        return

    # Envio imediato
    context.job_queue.run_once(_job_env_mensagem, when=2, data=job_data)
    tipo = "anexo" if tem_midia else "mensagem"
    await update.message.reply_text(
        f"✅ Enviando {tipo} para *{len(user_ids)}* cliente(s)...", parse_mode='Markdown'
    )

# ---------------------------------------------------------------------------
# /reset
# ---------------------------------------------------------------------------

async def reset_ids(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != PROFISSIONAL_CHAT_ID:
        await update.message.reply_text("⛔ Sem permissão.")
        return
    if not db["agendamentos"]:
        await update.message.reply_text("📭 Agenda vazia.")
        return

    ids_ord           = sorted(db["agendamentos"].keys(), key=lambda x: int(x))
    novos_agendamentos = {}
    mapeamento         = {}

    for novo_id, id_antigo in enumerate(ids_ord, start=1):
        ag              = db["agendamentos"][id_antigo]
        ag['id_sessao'] = novo_id
        novos_agendamentos[str(novo_id)] = ag
        mapeamento[id_antigo] = str(novo_id)

    db["agendamentos"] = novos_agendamentos
    db["proximo_id"]   = len(novos_agendamentos) + 1
    salvar_agenda(db)

    for job in context.job_queue.jobs():
        job.schedule_removal()
    for ag in db["agendamentos"].values():
        try:
            reprogramar_job(context, ag)
            if ag.get('temporario'):
                agendar_remocao_temporaria(context, ag)
        except Exception as e:
            logging.warning(f"Erro ao reprogramar job após reset: {e}")

    linhas = [f"`{a}` → `{n}`" for a, n in mapeamento.items() if a != n]
    if linhas:
        await update.message.reply_text(
            f"✅ *IDs reorganizados!*\nTotal: *{len(novos_agendamentos)}*\n\n" + "\n".join(linhas),
            parse_mode='Markdown',
        )
    else:
        await update.message.reply_text(
            f"✅ *IDs já estavam sequenciais.* Total: *{len(novos_agendamentos)}*",
            parse_mode='Markdown',
        )

# ---------------------------------------------------------------------------
# /menu
# ---------------------------------------------------------------------------

async def menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    is_prof = (update.effective_chat.id == PROFISSIONAL_CHAT_ID)

    cliente_buttons = [
        [InlineKeyboardButton("📅 Agendar sessão",  callback_data="menu_agendar"),
         InlineKeyboardButton("❌ Cancelar sessão", callback_data="menu_cancelar")],
    ]
    prof_buttons = [
        [InlineKeyboardButton("📋 Agenda Dom→Sáb",      callback_data="menu_list_horario"),
         InlineKeyboardButton("📆 Filtrar por dia",      callback_data="menu_list_dia_menu")],
        [InlineKeyboardButton("🗑️ Remover agendamento", callback_data="menu_remove_menu"),
         InlineKeyboardButton("🔄 Editar agendamento",   callback_data="menu_edit_menu")],
        [InlineKeyboardButton("💰 Registrar pagamento",  callback_data="menu_filter_menu"),
         InlineKeyboardButton("🧹 Limpar não pagos",     callback_data="menu_filter_limpar")],
        [InlineKeyboardButton("⏳ Ver pendentes",        callback_data="menu_nao_pagos"),
         InlineKeyboardButton("📨 Enviar mensagem",      callback_data="menu_env_menu")],
        [InlineKeyboardButton("🔢 Reorganizar IDs",      callback_data="menu_reset"),
         InlineKeyboardButton("📚 Ajuda completa",       callback_data="menu_help2")],
        # NOVO: linha extra de controles globais
        [InlineKeyboardButton("🔕 Pausar notificações",  callback_data="menu_off"),
         InlineKeyboardButton("🔔 Ativar notificações",  callback_data="menu_on")],
        [InlineKeyboardButton("🧹 Limpar tela",          callback_data="menu_limpa"),
         InlineKeyboardButton("🔴 Desligar bot",         callback_data="menu_desliga")],
    ]

    keyboard = cliente_buttons + (prof_buttons if is_prof else [])
    titulo   = "🎛️ *Menu Principal — Profissional*" if is_prof else "🎛️ *Menu*"

    # NOVO: mostra status de notificações no menu profissional
    if is_prof:
        status = "🔔 ATIVAS" if db.get("notificacoes_ativas", True) else "🔕 PAUSADAS"
        titulo += f"\n_Notificações: {status}_"

    # NOVO: para clientes, mantém o teclado persistente
    reply_kwargs = {
        'reply_markup': InlineKeyboardMarkup(keyboard),
        'parse_mode': 'Markdown',
    }

    await update.message.reply_text(
        f"{titulo}\nEscolha uma opção:",
        **reply_kwargs,
    )

    if not is_prof:
        try:
            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text="💡 _Use os botões fixos abaixo a qualquer momento._",
                reply_markup=TECLADO_CLIENTE,
                parse_mode='Markdown',
            )
        except Exception:
            pass


async def callback_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query   = update.callback_query
    await query.answer()
    data    = query.data
    chat_id = update.effective_chat.id
    is_prof = (chat_id == PROFISSIONAL_CHAT_ID)

    if data == "menu_agendar":
        keyboard = [
            [InlineKeyboardButton("Segunda", callback_data="dia_segunda"),
             InlineKeyboardButton("Terça",   callback_data="dia_terca")],
            [InlineKeyboardButton("Quarta",  callback_data="dia_quarta"),
             InlineKeyboardButton("Quinta",  callback_data="dia_quinta")],
            [InlineKeyboardButton("Sexta",   callback_data="dia_sexta"),
             InlineKeyboardButton("Sábado",  callback_data="dia_sabado")],
            [InlineKeyboardButton("Domingo", callback_data="dia_domingo")],
            [InlineKeyboardButton("🔙 Voltar ao menu", callback_data="menu_voltar")],
        ]
        await query.edit_message_text(
            "🗓 *Selecione o dia da semana:*",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode='Markdown',
        )
        return

    if data == "menu_cancelar":
        user_id = update.effective_user.id
        meus = {
            id_s: ag for id_s, ag in db["agendamentos"].items()
            if ag['user_id'] == user_id and not ag.get('temporario')
        }
        if not meus:
            await query.edit_message_text(
                "📭 Você não possui agendamentos ativos.\nUse /agendar para marcar uma sessão."
            )
            return
        keyboard = []
        for id_s, ag in sorted(meus.items(), key=lambda x: (
            ORDEM_DOM_SAB.get(x[1]['dia_num'], 9), x[1]['hora_real']
        )):
            pular = " 🚫" if ag.get('pular_semana') else ""
            label = f"📅 {ag['dia_texto'].capitalize()} {ag['hora_real']}{pular}"
            keyboard.append([InlineKeyboardButton(label, callback_data=f"meu_cancel_{id_s}")])
        keyboard.append([InlineKeyboardButton("🔙 Voltar ao menu", callback_data="menu_voltar")])
        await query.edit_message_text(
            "🗓 *Selecione o agendamento que deseja cancelar:*\n\n"
            "_(Cancelamentos só são permitidos com no mínimo 24h de antecedência)_",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode='Markdown',
        )
        return

    if data == "menu_list_horario":
        if not is_prof:
            await query.edit_message_text("⛔ Sem permissão.")
            return
        if not db["agendamentos"]:
            await query.edit_message_text("📭 Agenda vazia.")
            return

        ordenados = sorted(
            db["agendamentos"].values(),
            key=lambda ag: (ORDEM_DOM_SAB.get(ag['dia_num'], 9), ag['hora_real'])
        )
        emoji_mod = {"online": "💻", "presencial": "🏢"}
        linhas    = ["📋 *Agenda Completa — Dom → Sáb · 08h → 20h*\n━━━━━━━━━━━━━━━━━━━━━━━━\n"]
        dia_atual = None

        for ag in ordenados:
            dn = ag['dia_num']
            if dn != dia_atual:
                if dia_atual is not None:
                    linhas.append("")
                linhas.append(f"*{DIAS_EXIB.get(dn, ag['dia_texto'].capitalize())}*")
                dia_atual = dn
            mod    = ag.get('modalidade', 'presencial')
            em_mod = emoji_mod.get(mod, '🏢')
            pag    = ag.get('pagamento', 'Pendente')
            em_pag = "✅" if pag and pag != "Pendente" else "⏳"
            tag    = " `[tmp]`" if ag.get('temporario') else ""
            pular  = " `[falta esta semana]`" if ag.get('pular_semana') else ""
            linhas.append(
                f"  `{ag['hora_real']}` — 🆔`{ag['id_sessao']}` "
                f"{em_mod} {ag['nome_telegram']}{tag}{pular}\n"
                f"           📞 {ag['tel']}  {em_pag} {pag}"
            )

        texto_completo = "\n".join(linhas)
        if len(texto_completo) <= 4000:
            await query.edit_message_text(texto_completo, parse_mode='Markdown')
        else:
            await query.edit_message_text("📋 Agenda grande — enviando abaixo...")
            for i in range(0, len(texto_completo), 4000):
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=texto_completo[i:i+4000],
                    parse_mode='Markdown'
                )
        return

    if data == "menu_list_dia_menu":
        if not is_prof:
            await query.edit_message_text("⛔ Sem permissão.")
            return
        keyboard = [
            [InlineKeyboardButton("Domingo",  callback_data="mlist_domingo"),
             InlineKeyboardButton("Segunda",  callback_data="mlist_segunda")],
            [InlineKeyboardButton("Terça",    callback_data="mlist_terca"),
             InlineKeyboardButton("Quarta",   callback_data="mlist_quarta")],
            [InlineKeyboardButton("Quinta",   callback_data="mlist_quinta"),
             InlineKeyboardButton("Sexta",    callback_data="mlist_sexta")],
            [InlineKeyboardButton("Sábado",   callback_data="mlist_sabado")],
            [InlineKeyboardButton("📋 Todos", callback_data="mlist_all")],
            [InlineKeyboardButton("🔙 Voltar ao menu", callback_data="menu_voltar")],
        ]
        await query.edit_message_text(
            "📆 *Selecione o dia para ver os agendamentos:*",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode='Markdown',
        )
        return

    if data.startswith("mlist_"):
        if not is_prof:
            await query.edit_message_text("⛔ Sem permissão.")
            return
        filtro = data.split("_", 1)[1]

        if filtro == "all":
            emoji_mod = {"online": "💻", "presencial": "🏢"}
            linhas    = ["📋 *Todos os Agendamentos:*\n"]
            for id_s, ag in sorted(db["agendamentos"].items(), key=lambda x: int(x[0])):
                mod   = ag.get('modalidade', 'presencial')
                em    = emoji_mod.get(mod, '🏢')
                pag   = ag.get('pagamento', 'Pendente')
                em_pag = "✅" if pag and pag != "Pendente" else "⏳"
                tag   = " `[tmp]`" if ag.get('temporario') else ""
                pular = " `[falta]`" if ag.get('pular_semana') else ""
                linhas.append(
                    f"🆔 `{id_s}` | {ag['dia_texto'].capitalize()} `{ag['hora_real']}` "
                    f"| {em} {ag.get('modalidade','presencial').capitalize()} | {em_pag} {pag}\n"
                    f"   👤 {ag['nome_telegram']}  📞 {ag['tel']}{tag}{pular}"
                )
        else:
            ags = sorted(
                [ag for ag in db["agendamentos"].values() if ag['dia_texto'] == filtro],
                key=lambda ag: ag['hora_real']
            )
            if not ags:
                await query.edit_message_text(f"📭 Nenhum agendamento para {filtro}.")
                return
            emoji_mod = {"online": "💻", "presencial": "🏢"}
            linhas = [f"📋 *{filtro.capitalize()}*\n"]
            for ag in ags:
                mod   = ag.get('modalidade', 'presencial')
                em    = emoji_mod.get(mod, '🏢')
                pag   = ag.get('pagamento', 'Pendente')
                em_pag = "✅" if pag and pag != "Pendente" else "⏳"
                tag   = " `[tmp]`" if ag.get('temporario') else ""
                pular = " `[falta]`" if ag.get('pular_semana') else ""
                linhas.append(
                    f"🆔 `{ag['id_sessao']}` | `{ag['hora_real']}` "
                    f"| {em} {mod.capitalize()} | {em_pag} {pag}\n"
                    f"   👤 {ag['nome_telegram']}  📞 {ag['tel']}{tag}{pular}"
                )

        texto = "\n".join(linhas)
        if len(texto) <= 4000:
            await query.edit_message_text(texto, parse_mode='Markdown')
        else:
            await query.edit_message_text("📋 Lista grande — enviando abaixo...")
            for i in range(0, len(texto), 4000):
                await context.bot.send_message(chat_id=chat_id, text=texto[i:i+4000], parse_mode='Markdown')
        return

    if data == "menu_remove_menu":
        if not is_prof:
            await query.edit_message_text("⛔ Sem permissão.")
            return
        if not db["agendamentos"]:
            await query.edit_message_text("📭 Agenda vazia, nada para remover.")
            return
        keyboard = []
        for id_s, ag in sorted(db["agendamentos"].items(), key=lambda x: (
            ORDEM_DOM_SAB.get(x[1]['dia_num'], 9), x[1]['hora_real']
        )):
            tag  = " [tmp]" if ag.get('temporario') else ""
            label = f"🗑️ {ag['id_sessao']} | {ag['dia_texto'].capitalize()} {ag['hora_real']} — {ag['nome_telegram']}{tag}"
            keyboard.append([InlineKeyboardButton(label, callback_data=f"mremove_{id_s}")])
        keyboard.append([InlineKeyboardButton("🔙 Voltar ao menu", callback_data="menu_voltar")])
        await query.edit_message_text(
            "🗑️ *Selecione o agendamento para remover:*",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode='Markdown',
        )
        return

    if data.startswith("mremove_"):
        if not is_prof:
            await query.edit_message_text("⛔ Sem permissão.")
            return
        id_str = data.split("_", 1)[1]
        ag     = db["agendamentos"].pop(id_str, None)
        if ag:
            for job in context.job_queue.get_jobs_by_name(id_str):
                job.schedule_removal()
            for job in context.job_queue.get_jobs_by_name(f"15min_{id_str}"):
                job.schedule_removal()
            for job in context.job_queue.get_jobs_by_name(f"temp_remove_{id_str}"):
                job.schedule_removal()
            salvar_agenda(db)
            await query.edit_message_text(
                f"✅ Agendamento 🆔 `{id_str}` | *{ag['nome_telegram']}* removido.",
                parse_mode='Markdown',
            )
        else:
            await query.edit_message_text("⚠️ Agendamento não encontrado.")
        return

    if data == "menu_edit_menu":
        if not is_prof:
            await query.edit_message_text("⛔ Sem permissão.")
            return
        if not db["agendamentos"]:
            await query.edit_message_text("📭 Agenda vazia.")
            return
        keyboard = []
        for id_s, ag in sorted(db["agendamentos"].items(), key=lambda x: (
            ORDEM_DOM_SAB.get(x[1]['dia_num'], 9), x[1]['hora_real']
        )):
            label = f"✏️ {ag['id_sessao']} | {ag['dia_texto'].capitalize()} {ag['hora_real']} — {ag['nome_telegram']}"
            keyboard.append([InlineKeyboardButton(label, callback_data=f"medit_sel_{id_s}")])
        keyboard.append([InlineKeyboardButton("🔙 Voltar ao menu", callback_data="menu_voltar")])
        await query.edit_message_text(
            "🔄 *Selecione o agendamento para editar:*",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode='Markdown',
        )
        return

    if data.startswith("medit_sel_"):
        if not is_prof:
            await query.edit_message_text("⛔ Sem permissão.")
            return
        id_str = data.split("_", 2)[2]
        ag     = db["agendamentos"].get(id_str)
        if not ag:
            await query.edit_message_text("⚠️ Agendamento não encontrado.")
            return
        keyboard = [
            [InlineKeyboardButton("📅 Mudar dia",      callback_data=f"medit_dia_{id_str}"),
             InlineKeyboardButton("⏰ Mudar horário",   callback_data=f"medit_hora_{id_str}")],
            [InlineKeyboardButton("💻 Online",         callback_data=f"medit_mod_online_{id_str}"),
             InlineKeyboardButton("🏢 Presencial",     callback_data=f"medit_mod_presencial_{id_str}")],
            [InlineKeyboardButton("🔙 Voltar", callback_data="menu_edit_menu")],
        ]
        await query.edit_message_text(
            f"✏️ *Editando ID {id_str}*\n"
            f"👤 {ag['nome_telegram']} | 📅 {ag['dia_texto'].capitalize()} {ag['hora_real']}\n\n"
            f"O que deseja alterar?",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode='Markdown',
        )
        return

    if data.startswith("medit_dia_"):
        if not is_prof:
            await query.edit_message_text("⛔ Sem permissão.")
            return
        id_str = data.split("_", 2)[2]
        keyboard = [
            [InlineKeyboardButton("Segunda", callback_data=f"medit_novodia_segunda_{id_str}"),
             InlineKeyboardButton("Terça",   callback_data=f"medit_novodia_terca_{id_str}")],
            [InlineKeyboardButton("Quarta",  callback_data=f"medit_novodia_quarta_{id_str}"),
             InlineKeyboardButton("Quinta",  callback_data=f"medit_novodia_quinta_{id_str}")],
            [InlineKeyboardButton("Sexta",   callback_data=f"medit_novodia_sexta_{id_str}"),
             InlineKeyboardButton("Sábado",  callback_data=f"medit_novodia_sabado_{id_str}")],
            [InlineKeyboardButton("Domingo", callback_data=f"medit_novodia_domingo_{id_str}")],
            [InlineKeyboardButton("🔙 Voltar", callback_data=f"medit_sel_{id_str}")],
        ]
        await query.edit_message_text(
            f"📅 *Selecione o novo dia para ID {id_str}:*",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode='Markdown',
        )
        return

    if data.startswith("medit_novodia_"):
        if not is_prof:
            await query.edit_message_text("⛔ Sem permissão.")
            return
        partes = data.split("_")
        novo_dia = partes[2]
        id_str   = partes[3]
        ag = db["agendamentos"].get(id_str)
        if not ag:
            await query.edit_message_text("⚠️ Não encontrado.")
            return
        ag['dia_texto'] = novo_dia
        ag['dia_num']   = DIAS_MAPA.get(novo_dia)
        reprogramar_job(context, ag)
        salvar_agenda(db)
        try:
            await context.bot.send_message(
                ag['user_id'],
                f"🔄 *Atualização:* Sua sessão foi transferida para *{novo_dia.capitalize()}*.",
                parse_mode='Markdown',
            )
        except Exception:
            pass
        await query.edit_message_text(
            f"✅ ID `{id_str}` transferido para *{novo_dia.capitalize()}*.",
            parse_mode='Markdown',
        )
        return

    if data.startswith("medit_hora_"):
        if not is_prof:
            await query.edit_message_text("⛔ Sem permissão.")
            return
        id_str = data.split("_", 2)[2]
        horas  = ["08:00","09:00","10:00","11:00",
                  "13:00","14:00","15:00","16:00",
                  "17:00","18:00","19:00","20:00"]
        keyboard = [
            [InlineKeyboardButton(h, callback_data=f"medit_novohora_{h}_{id_str}") for h in horas[i:i+3]]
            for i in range(0, len(horas), 3)
        ]
        keyboard.append([InlineKeyboardButton("🔙 Voltar", callback_data=f"medit_sel_{id_str}")])
        await query.edit_message_text(
            f"⏰ *Selecione o novo horário para ID {id_str}:*",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode='Markdown',
        )
        return

    if data.startswith("medit_novohora_"):
        if not is_prof:
            await query.edit_message_text("⛔ Sem permissão.")
            return
        partes    = data.split("_")
        novo_hora = partes[2]
        id_str    = partes[3]
        ag = db["agendamentos"].get(id_str)
        if not ag:
            await query.edit_message_text("⚠️ Não encontrado.")
            return
        ag['hora_real'] = novo_hora
        reprogramar_job(context, ag)
        salvar_agenda(db)
        try:
            await context.bot.send_message(
                ag['user_id'],
                f"🔄 *Atualização:* Sua sessão foi remarcada para *{novo_hora}*.",
                parse_mode='Markdown',
            )
        except Exception:
            pass
        await query.edit_message_text(
            f"✅ ID `{id_str}` remarcado para *{novo_hora}*.",
            parse_mode='Markdown',
        )
        return

    if data.startswith("medit_mod_"):
        if not is_prof:
            await query.edit_message_text("⛔ Sem permissão.")
            return
        partes     = data.split("_")
        modalidade = partes[2]
        id_str     = partes[3]
        ag = db["agendamentos"].get(id_str)
        if not ag:
            await query.edit_message_text("⚠️ Não encontrado.")
            return
        ag['modalidade'] = modalidade
        salvar_agenda(db)
        emoji = "💻" if modalidade == 'online' else "🏢"
        try:
            await context.bot.send_message(
                ag['user_id'],
                f"🔄 *Atualização:* Sua sessão agora é *{emoji} {modalidade.capitalize()}*.",
                parse_mode='Markdown',
            )
        except Exception:
            pass
        await query.edit_message_text(
            f"✅ ID `{id_str}` modalidade alterada para *{emoji} {modalidade.capitalize()}*.",
            parse_mode='Markdown',
        )
        return

    if data == "menu_filter_menu":
        if not is_prof:
            await query.edit_message_text("⛔ Sem permissão.")
            return
        pendentes = {
            id_s: ag for id_s, ag in db["agendamentos"].items()
            if ag.get('pagamento', 'Pendente') == 'Pendente'
        }
        if not pendentes:
            await query.edit_message_text("✅ Todos os agendamentos já têm pagamento registrado.")
            return
        keyboard = []
        for id_s, ag in sorted(pendentes.items(), key=lambda x: (
            ORDEM_DOM_SAB.get(x[1]['dia_num'], 9), x[1]['hora_real']
        )):
            label = f"💳 {ag['id_sessao']} | {ag['dia_texto'].capitalize()} {ag['hora_real']} — {ag['nome_telegram']}"
            keyboard.append([InlineKeyboardButton(label, callback_data=f"mpag_sel_{id_s}")])
        keyboard.append([InlineKeyboardButton("🔙 Voltar ao menu", callback_data="menu_voltar")])
        await query.edit_message_text(
            "💰 *Selecione o agendamento para registrar pagamento:*",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode='Markdown',
        )
        return

    if data.startswith("mpag_sel_"):
        if not is_prof:
            await query.edit_message_text("⛔ Sem permissão.")
            return
        id_str = data.split("_", 2)[2]
        keyboard = [
            [InlineKeyboardButton("💰 Pix",         callback_data=f"mpag_ok_Pix_{id_str}"),
             InlineKeyboardButton("💵 Dinheiro",    callback_data=f"mpag_ok_Dinheiro_{id_str}")],
            [InlineKeyboardButton("💳 Cartão",      callback_data=f"mpag_ok_Cartão_{id_str}"),
             InlineKeyboardButton("🏦 Transferência", callback_data=f"mpag_ok_Transferência_{id_str}")],
            [InlineKeyboardButton("🔙 Voltar", callback_data="menu_filter_menu")],
        ]
        ag = db["agendamentos"].get(id_str, {})
        await query.edit_message_text(
            f"💰 *Registrar pagamento — ID {id_str}*\n"
            f"👤 {ag.get('nome_telegram','')} | 📞 {ag.get('tel','')}\n\n"
            f"Selecione o método:",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode='Markdown',
        )
        return

    if data.startswith("mpag_ok_"):
        if not is_prof:
            await query.edit_message_text("⛔ Sem permissão.")
            return
        partes = data.split("_", 3)
        metodo = partes[2]
        id_str = partes[3]
        if id_str in db["agendamentos"]:
            db["agendamentos"][id_str]["pagamento"] = f"💰 {metodo}"
            salvar_agenda(db)
            ag = db["agendamentos"][id_str]
            await query.edit_message_text(
                f"✅ Pagamento registrado!\n"
                f"🆔 `{id_str}` | 👤 {ag['nome_telegram']}\n"
                f"💰 Método: *{metodo}*",
                parse_mode='Markdown',
            )
        else:
            await query.edit_message_text("⚠️ Agendamento não encontrado.")
        return

    if data == "menu_filter_limpar":
        if not is_prof:
            await query.edit_message_text("⛔ Sem permissão.")
            return
        pendentes = [
            id_s for id_s, ag in db["agendamentos"].items()
            if ag.get('pagamento', 'Pendente') == 'Pendente'
        ]
        if not pendentes:
            await query.edit_message_text("✅ Nenhum agendamento pendente encontrado.")
            return
        keyboard = [[
            InlineKeyboardButton(f"✅ Confirmar ({len(pendentes)} removidos)", callback_data="mfiltro_confirmar_limpar"),
            InlineKeyboardButton("❌ Cancelar", callback_data="menu_voltar"),
        ]]
        await query.edit_message_text(
            f"⚠️ *Atenção!*\n\n"
            f"Serão removidos *{len(pendentes)}* agendamento(s) com pagamento pendente:\n"
            f"IDs: `{', '.join(pendentes)}`\n\n"
            f"Confirma?",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode='Markdown',
        )
        return

    if data == "mfiltro_confirmar_limpar":
        if not is_prof:
            await query.edit_message_text("⛔ Sem permissão.")
            return
        ids_removidos = []
        for id_str in list(db["agendamentos"].keys()):
            pag = db["agendamentos"][id_str].get('pagamento', 'Pendente')
            if pag == 'Pendente' or pag == '':
                ids_removidos.append(id_str)
                for job in context.job_queue.get_jobs_by_name(id_str):
                    job.schedule_removal()
                for job in context.job_queue.get_jobs_by_name(f"15min_{id_str}"):
                    job.schedule_removal()
                del db["agendamentos"][id_str]
        salvar_agenda(db)
        if ids_removidos:
            await query.edit_message_text(
                f"🗑️ *{len(ids_removidos)} agendamento(s) removido(s):*\n"
                f"IDs: `{', '.join(ids_removidos)}`",
                parse_mode='Markdown',
            )
        else:
            await query.edit_message_text("✅ Nenhum pendente encontrado.")
        return

    if data == "menu_nao_pagos":
        if not is_prof:
            await query.edit_message_text("⛔ Sem permissão.")
            return
        pendentes = {
            id_s: ag for id_s, ag in db["agendamentos"].items()
            if ag.get('pagamento', 'Pendente') == 'Pendente'
        }
        if not pendentes:
            await query.edit_message_text("✅ Todos os agendamentos têm pagamento registrado.")
            return
        linhas = [f"⏳ *Pendentes de pagamento ({len(pendentes)}):*\n"]
        for id_s, ag in sorted(pendentes.items(), key=lambda x: int(x[0])):
            linhas.append(
                f"🆔 `{id_s}` | {ag['dia_texto'].capitalize()} `{ag['hora_real']}` "
                f"| 👤 {ag['nome_telegram']} | 📞 {ag['tel']}"
            )
        await query.edit_message_text("\n".join(linhas), parse_mode='Markdown')
        return

    if data == "menu_env_menu":
        if not is_prof:
            await query.edit_message_text("⛔ Sem permissão.")
            return
        await query.edit_message_text(
            "📨 *Enviar mensagem (/env)*\n\n"
            "💬 *Texto puro (digite no chat):*\n"
            "`/env id 1 Olá!` — para um cliente\n"
            "`/env full Aviso geral` — para todos\n"
            "`/env id 1 texto horario 18:00` — agendado\n"
            "`/env id 1 texto data 20/05/2026` — em data específica\n"
            "`/env id 1 texto dia sexta` — próxima sexta\n\n"
            "📎 *Com anexo (foto/vídeo/áudio/voz/etc):*\n"
            "• Envie a mídia com a *legenda* `/env full` ou `/env id 1,3`\n"
            "• OU responda à mídia com `/env full`\n"
            "• Combina com agendamento: `/env full data 20/05/2026`",
            parse_mode='Markdown',
        )
        return

    if data == "menu_reset":
        if not is_prof:
            await query.edit_message_text("⛔ Sem permissão.")
            return
        if not db["agendamentos"]:
            await query.edit_message_text("📭 Agenda vazia.")
            return
        keyboard = [[
            InlineKeyboardButton("✅ Confirmar reorganização", callback_data="mreset_confirmar"),
            InlineKeyboardButton("❌ Cancelar", callback_data="menu_voltar"),
        ]]
        await query.edit_message_text(
            f"🔢 *Reorganizar IDs?*\n\n"
            f"Total de agendamentos: *{len(db['agendamentos'])}*\n"
            f"Os IDs serão renumerados de 1 em diante.\n\n"
            f"Confirma?",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode='Markdown',
        )
        return

    if data == "mreset_confirmar":
        if not is_prof:
            await query.edit_message_text("⛔ Sem permissão.")
            return
        ids_ord            = sorted(db["agendamentos"].keys(), key=lambda x: int(x))
        novos_agendamentos = {}
        mapeamento         = {}
        for novo_id, id_antigo in enumerate(ids_ord, start=1):
            ag              = db["agendamentos"][id_antigo]
            ag['id_sessao'] = novo_id
            novos_agendamentos[str(novo_id)] = ag
            mapeamento[id_antigo] = str(novo_id)
        db["agendamentos"] = novos_agendamentos
        db["proximo_id"]   = len(novos_agendamentos) + 1
        salvar_agenda(db)
        for job in context.job_queue.jobs():
            job.schedule_removal()
        for ag in db["agendamentos"].values():
            try:
                reprogramar_job(context, ag)
                if ag.get('temporario'):
                    agendar_remocao_temporaria(context, ag)
            except Exception as e:
                logging.warning(f"Erro ao reprogramar: {e}")
        linhas = [f"`{a}` → `{n}`" for a, n in mapeamento.items() if a != n]
        texto  = (
            f"✅ *IDs reorganizados!* Total: *{len(novos_agendamentos)}*\n\n"
            + ("\n".join(linhas) if linhas else "IDs já estavam sequenciais.")
        )
        await query.edit_message_text(texto, parse_mode='Markdown')
        return

    # NOVO: botões para /off, /on, /limpa, /desliga no menu
    if data == "menu_off":
        if not is_prof:
            await query.edit_message_text("⛔ Sem permissão.")
            return
        db["notificacoes_ativas"] = False
        salvar_agenda(db)
        await query.edit_message_text(
            "🔕 *Notificações DESATIVADAS.*\n"
            "Use o menu novamente para reativar com 🔔.",
            parse_mode='Markdown',
        )
        return

    if data == "menu_on":
        if not is_prof:
            await query.edit_message_text("⛔ Sem permissão.")
            return
        db["notificacoes_ativas"] = True
        salvar_agenda(db)
        await query.edit_message_text(
            "🔔 *Notificações REATIVADAS.*",
            parse_mode='Markdown',
        )
        return

    if data == "menu_limpa":
        if not is_prof:
            await query.edit_message_text("⛔ Sem permissão.")
            return
        await query.edit_message_text("🧹 Limpando tela...")
        blank_lines = ("\u2800\n" * 35)
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"{blank_lines}🧹 *Tela limpa.*",
            parse_mode='Markdown',
        )
        return

    if data == "menu_desliga":
        if not is_prof:
            await query.edit_message_text("⛔ Sem permissão.")
            return
        keyboard = [[
            InlineKeyboardButton("🔴 SIM, desligar", callback_data="mdesliga_confirmar"),
            InlineKeyboardButton("❌ Cancelar",       callback_data="menu_voltar"),
        ]]
        await query.edit_message_text(
            "⚠️ *Tem certeza que deseja desligar o bot?*\n"
            "_Você precisará reiniciá-lo manualmente no servidor._",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode='Markdown',
        )
        return

    if data == "mdesliga_confirmar":
        if not is_prof:
            await query.edit_message_text("⛔ Sem permissão.")
            return
        await query.edit_message_text(
            "🔴 *Bot desligando...*\nAgenda salva.",
            parse_mode='Markdown',
        )
        salvar_agenda(db)
        async def _shutdown():
            await asyncio.sleep(1)
            os._exit(0)
        asyncio.create_task(_shutdown())
        return

    if data == "menu_help2":
        if not is_prof:
            await query.edit_message_text("⛔ Sem permissão.")
            return
        await query.edit_message_text(_help2_text(), parse_mode='Markdown')
        return

    if data == "menu_voltar":
        is_prof_now = (update.effective_chat.id == PROFISSIONAL_CHAT_ID)
        cliente_buttons = [
            [InlineKeyboardButton("📅 Agendar sessão",  callback_data="menu_agendar"),
             InlineKeyboardButton("❌ Cancelar sessão", callback_data="menu_cancelar")],
        ]
        prof_buttons = [
            [InlineKeyboardButton("📋 Agenda Dom→Sáb",      callback_data="menu_list_horario"),
             InlineKeyboardButton("📆 Filtrar por dia",      callback_data="menu_list_dia_menu")],
            [InlineKeyboardButton("🗑️ Remover agendamento", callback_data="menu_remove_menu"),
             InlineKeyboardButton("🔄 Editar agendamento",   callback_data="menu_edit_menu")],
            [InlineKeyboardButton("💰 Registrar pagamento",  callback_data="menu_filter_menu"),
             InlineKeyboardButton("🧹 Limpar não pagos",     callback_data="menu_filter_limpar")],
            [InlineKeyboardButton("⏳ Ver pendentes",        callback_data="menu_nao_pagos"),
             InlineKeyboardButton("📨 Enviar mensagem",      callback_data="menu_env_menu")],
            [InlineKeyboardButton("🔢 Reorganizar IDs",      callback_data="menu_reset"),
             InlineKeyboardButton("📚 Ajuda completa",       callback_data="menu_help2")],
            [InlineKeyboardButton("🔕 Pausar notificações",  callback_data="menu_off"),
             InlineKeyboardButton("🔔 Ativar notificações",  callback_data="menu_on")],
            [InlineKeyboardButton("🧹 Limpar tela",          callback_data="menu_limpa"),
             InlineKeyboardButton("🔴 Desligar bot",         callback_data="menu_desliga")],
        ]
        keyboard = cliente_buttons + (prof_buttons if is_prof_now else [])
        titulo   = "🎛️ *Menu Principal — Profissional*" if is_prof_now else "🎛️ *Menu*"
        if is_prof_now:
            status = "🔔 ATIVAS" if db.get("notificacoes_ativas", True) else "🔕 PAUSADAS"
            titulo += f"\n_Notificações: {status}_"
        await query.edit_message_text(
            f"{titulo}\nEscolha uma opção:",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode='Markdown',
        )
        return

# ---------------------------------------------------------------------------
# /help2 — texto completo (também usado pelo botão "Ajuda completa")
# ---------------------------------------------------------------------------

def _help2_text():
    return (
        "📚 *CENTRAL DE COMANDOS*\n"
        "━━━━━━━━━━━━━━━━━━━━━━━\n\n"
        "📅 *AGENDAMENTO*\n"
        "`/agendar` — Interativo por botões\n"
        "`/agendar <dia> <HH:MM> <tel> <online|presencial>`\n\n"
        "❌ *CANCELAMENTO (cliente)*\n"
        "`/cancelar` — Botões para selecionar e cancelar sessão\n"
        "• Bloqueado com < 24h de antecedência\n"
        "• Opções: cancelar para sempre ou só essa semana\n\n"
        "━━━━━━━━━━━━━━━━━━━━━━━\n"
        "📋 *LISTAGEM*\n"
        "`/list dia horario` — Agenda Dom→Sáb (com telefone)\n"
        "`/list all` — Todos (com telefone)\n"
        "`/list dia <dia>` — Por dia (com telefone)\n"
        "`/list id <ids>` — IDs específicos (com telefone)\n\n"
        "━━━━━━━━━━━━━━━━━━━━━━━\n"
        "🗑️ *REMOÇÃO*\n"
        "`/remove all` · `/remove id 3` · `/remove id 1-9`\n\n"
        "━━━━━━━━━━━━━━━━━━━━━━━\n"
        "🔄 *EDIÇÃO*\n"
        "`/edit id 1 dia domingo` · `/edit id 1-9 horario 19:00`\n\n"
        "━━━━━━━━━━━━━━━━━━━━━━━\n"
        "💰 *PAGAMENTO*\n"
        "`/filter id 1 pix` · `/filter id 1,5 dinheiro`\n"
        "`/filter limpar` — Remove pendentes\n"
        "`/filter nao_pagos` — Lista pendentes\n"
        "🤖 Auto: mensagens com R$/$ cruzam por nome+tel\n\n"
        "━━━━━━━━━━━━━━━━━━━━━━━\n"
        "📨 *ENVIO (/env) — texto + anexos*\n"
        "💬 Texto: `/env id 1 texto` · `/env full texto`\n"
        "📎 Anexo: envie mídia com legenda `/env full` ou `/env id 1`\n"
        "📎 Anexo: responda à mídia com `/env full`\n"
        "⏰ Agendado: `... horario HH:MM` · `... data DD/MM/AAAA` · `... dia sexta`\n"
        "Anexos suportados: foto, vídeo, áudio, voz, documento, sticker, GIF, enquete, contato, localização.\n\n"
        "━━━━━━━━━━━━━━━━━━━━━━━\n"
        "🔢 *ORGANIZAÇÃO*\n"
        "`/reset` — Renumera IDs\n\n"
        "━━━━━━━━━━━━━━━━━━━━━━━\n"
        "🔔 *CONTROLE DE NOTIFICAÇÕES*\n"
        "`/off` — Pausa lembretes (1h e 15min) para cliente e profissional\n"
        "`/on` — Reativa lembretes\n\n"
        "━━━━━━━━━━━━━━━━━━━━━━━\n"
        "🧹 *UTILITÁRIOS*\n"
        "`/limpa` — Empurra o histórico da tela\n"
        "`/desliga` — Encerra o bot (salva agenda antes)\n"
        "`/start` — Mostra teclado de botões (cliente)\n"
        "`/menu` — Painel interativo\n\n"
        "━━━━━━━━━━━━━━━━━━━━━━━\n"
        "⚠️ *TAGS*\n"
        "`[tmp]` — Temporário\n"
        "`[falta]` — Cancelou só essa semana\n"
        "💰 — Pagamento confirmado"
    )


async def help2(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != PROFISSIONAL_CHAT_ID:
        await update.message.reply_text("⛔ Sem permissão.")
        return
    await update.message.reply_text(_help2_text(), parse_mode='Markdown')

# ---------------------------------------------------------------------------
# Wrappers com /help embutido
# ---------------------------------------------------------------------------

async def list_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.args and context.args[0].lower() == "help":
        await update.message.reply_text(
            "📋 *Ajuda: /list*\n\n"
            "`/list dia horario` — Agenda ordenada Dom→Sáb (com telefone)\n"
            "`/list all` — Lista tudo (com telefone)\n"
            "`/list dia segunda` — Filtra por dia (com telefone)\n"
            "`/list id 1,5,7` — IDs específicos (com telefone)",
            parse_mode='Markdown',
        )
    else:
        await listar(update, context)


async def remove_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.args and context.args[0].lower() == "help":
        await update.message.reply_text(
            "🗑️ *Ajuda: /remove*\n\n"
            "`/remove all` · `/remove id 1` · `/remove id 1-9` · `/remove id 1,6,9`",
            parse_mode='Markdown',
        )
    else:
        await remover(update, context)


async def edit_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.args and context.args[0].lower() == "help":
        await update.message.reply_text(
            "🔄 *Ajuda: /edit*\n\n"
            "`/edit id 1 dia domingo`\n"
            "`/edit id 1-9 horario 19:00`\n"
            "`/edit id 1,5 dia sexta,sabado`",
            parse_mode='Markdown',
        )
    else:
        await editar(update, context)


async def filter_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.args and context.args[0].lower() == "help":
        await update.message.reply_text(
            "💰 *Ajuda: /filter*\n\n"
            "`/filter id 1 pix` · `/filter id 1,5 dinheiro`\n"
            "`/filter limpar` — Remove pendentes (sem 💰)\n"
            "`/filter nao_pagos` — Lista pendentes sem remover\n"
            "🤖 Auto: mensagens com R$/$ cruzam nome+tel",
            parse_mode='Markdown',
        )
    else:
        await filtrar(update, context)

# ---------------------------------------------------------------------------
# Post-init: recarrega jobs e registra comandos
# ---------------------------------------------------------------------------

async def post_init(application: Application):
    # Recarrega jobs dos agendamentos salvos
    for id_s, c in db["agendamentos"].items():
        try:
            reprogramar_job(application, c)
            if c.get('temporario'):
                agendar_remocao_temporaria(application, c)
        except Exception as e:
            logging.warning(f"Não foi possível reagendar job {id_s}: {e}")

    # NOVO: registra os comandos do bot no menu "/"
    cliente_cmds = [
        BotCommand("agendar",  "📅 Agendar sessão"),
        BotCommand("cancelar", "❌ Cancelar sessão"),
        BotCommand("menu",     "🎛️ Abrir menu"),
        BotCommand("start",    "🚀 Iniciar / mostrar botões"),
    ]
    prof_cmds = cliente_cmds + [
        BotCommand("list",    "📋 Listar agendamentos"),
        BotCommand("remove",  "🗑️ Remover"),
        BotCommand("edit",    "🔄 Editar"),
        BotCommand("filter",  "💰 Pagamento"),
        BotCommand("env",     "📨 Enviar mensagem/anexo"),
        BotCommand("reset",   "🔢 Reorganizar IDs"),
        BotCommand("off",     "🔕 Pausar notificações"),
        BotCommand("on",      "🔔 Reativar notificações"),
        BotCommand("limpa",   "🧹 Limpar tela"),
        BotCommand("desliga", "🔴 Desligar bot"),
        BotCommand("help2",   "📚 Ajuda completa"),
    ]
    try:
        await application.bot.set_my_commands(
            cliente_cmds,
            scope=BotCommandScopeAllPrivateChats(),
        )
        await application.bot.set_my_commands(
            prof_cmds,
            scope=BotCommandScopeChat(chat_id=PROFISSIONAL_CHAT_ID),
        )
        logging.info("Comandos do bot registrados (set_my_commands).")
    except Exception as e:
        logging.warning(f"Falha ao registrar comandos: {e}")

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    app = Application.builder().token(TOKEN).post_init(post_init).build()

    # Comandos
    app.add_handler(CommandHandler("start",    start_cmd))   # NOVO
    app.add_handler(CommandHandler("agendar",  agendar))
    app.add_handler(CommandHandler("cancelar", cancelar))
    app.add_handler(CommandHandler("list",     list_help))
    app.add_handler(CommandHandler("remove",   remove_help))
    app.add_handler(CommandHandler("edit",     edit_help))
    app.add_handler(CommandHandler("filter",   filter_help))
    app.add_handler(CommandHandler("env",      env_command))
    app.add_handler(CommandHandler("help2",    help2))
    app.add_handler(CommandHandler("reset",    reset_ids))
    app.add_handler(CommandHandler("menu",     menu))
    # NOVOS:
    app.add_handler(CommandHandler("limpa",    limpa_cmd))
    app.add_handler(CommandHandler("desliga",  desliga_cmd))
    app.add_handler(CommandHandler("off",      off_cmd))
    app.add_handler(CommandHandler("on",       on_cmd))

    # Callbacks
    app.add_handler(CallbackQueryHandler(
        callback_menu,
        pattern=r"^(menu_|mlist_|mremove_|medit_|mpag_|mreset_|mfiltro_|mdesliga_)"
    ))
    app.add_handler(CallbackQueryHandler(
        callback_agendar,
        pattern=r"^(dia_|hora_|modalidade_|meu_cancel_|cancel_perm_|cancel_semana_)"
    ))

    # Mensagens de texto
    app.add_handler(MessageHandler(
        filters.TEXT & ~filters.COMMAND & filters.Chat(PROFISSIONAL_CHAT_ID),
        filtrar_pagamento_automatico,
    ))
    app.add_handler(MessageHandler(
        filters.TEXT & ~filters.COMMAND,
        receber_telefone,
    ))

    print("✅ Bot rodando — /limpa /desliga /off /on /env com anexos · botões cliente ativos...")
    app.run_polling()


if __name__ == '__main__':
    main()
