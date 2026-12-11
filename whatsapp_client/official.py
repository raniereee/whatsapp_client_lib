import uuid
import structlog
from whatsapp_client import config, meta_http
from z1monitoring_models.models.messages import MessageWpp
from z1monitoring_models.models.waid_messageid_rel import TemplateMessageIdRel

# from monitoring.utils.miscs import generate_string_id

log = structlog.get_logger()


def _resolve_channel(channel):
    """Normaliza o channel para o phone_number_id canônico via
    config.CHANNEL_ALIASES (injetado pelo app). Sem alias, retorna o próprio
    channel — então é seguro chamar em qualquer método de envio."""
    return config.CHANNEL_ALIASES.get(channel, channel)


class Message:
    msisdn = "(48) 98833-1991"
    text = "1"
    chat_id = "(48) 98833-1991"
    channel = ""
    # wamid DESTA mensagem (o `id` do webhook). É o alvo de uma reação nossa
    # (send_reaction) — reagir exige o wamid da mensagem recebida.
    wamid = None
    unique_id = None
    msg_type = None
    flow_token = None
    flow_response_json = None
    bsuid = None
    image_id = None
    image_mime = None
    document_id = None
    document_mime = None
    file_name = None
    audio_id = None
    audio_mime = None
    video_id = None
    video_mime = None
    sticker_id = None
    sticker_mime = None
    sticker_animated = False
    reaction_emoji = None
    reacted_wamid = None
    # wamid da mensagem NOSSA que esta responde (context.id do webhook): vem
    # em clique de botão/lista e em resposta citada. É o que amarra um clique
    # à pergunta exata que o ofereceu, mesmo com outras mensagens no meio.
    replied_wamid = None
    latitude = None
    longitude = None
    location_name = None
    location_address = None
    contacts = None


# Lista interativa da Meta: título da linha até 24 caracteres, descrição até
# 72, id até 200. O clique devolve o título, e não o texto que o app mandou.
LIST_ROW_TITLE_MAX = 24
LIST_ROW_DESCRIPTION_MAX = 72
LIST_ROW_ID_MAX = 200
_LIST_ROW_TEXT_SEPARATOR = "+"


def list_rows_payload(rows):
    """Linhas da lista no formato da Meta.

    Linha que passa de 24 caracteres tem o título cortado com "…", e o texto
    inteiro vai no id (depois do "+") e na descrição. Sem isso, duas granjas
    "Ricardo Dalla Costa UND01" e "UND02" viravam o mesmo título, o clique
    voltava "Ricardo Dalla Costa UND…", casava com as duas e o bot reabria a
    lista: 6 cliques em loop em 09/12/2026. O id carrega o texto inteiro pro
    `decode_msg` devolver o que o app mandou; a descrição mostra o nome
    inteiro ao usuário, que antes via duas linhas iguais."""
    payload = []
    for row in rows:
        row_id = uuid.uuid4().hex
        if len(row) <= LIST_ROW_TITLE_MAX:
            payload.append({"id": row_id, "title": row})
            continue
        item = {"id": row_id, "title": row[: LIST_ROW_TITLE_MAX - 1] + "…"}
        full_id = f"{row_id}{_LIST_ROW_TEXT_SEPARATOR}{row}"
        if len(full_id) <= LIST_ROW_ID_MAX:
            item["id"] = full_id
        item["description"] = row if len(row) <= LIST_ROW_DESCRIPTION_MAX else row[: LIST_ROW_DESCRIPTION_MAX - 1] + "…"
        payload.append(item)
    return payload


def row_text_from_list_reply(list_reply):
    """Texto da linha clicada: o inteiro, quando o id o carrega (linha cortada
    no título, ver `list_rows_payload`); senão o título."""
    row_id = list_reply.get("id") or ""
    if _LIST_ROW_TEXT_SEPARATOR in row_id:
        full_text = row_id.split(_LIST_ROW_TEXT_SEPARATOR, 1)[1]
        if full_text:
            return full_text
    return list_reply.get("title")


def decode_msg(infos):
    m = Message()
    m.msisdn = infos.get("from")
    # BSUID (Business-Scoped User ID da Meta): identidade resiliente quando
    # o número (`from`) vier ausente ou como BSUID. Fase 1.
    m.bsuid = infos.get("from_user_id")
    m.msg_type = infos.get("type")
    m.wamid = infos.get("id")
    m.replied_wamid = (infos.get("context") or {}).get("id")
    if m.msg_type == "text":
        m.text = infos.get("text").get("body")

    elif m.msg_type == "interactive":
        interactive = infos.get("interactive")

        if interactive.get("type") == "list_reply":
            # {'type': 'list_reply', 'list_reply': {'id': '3437712b9441402687e95abb9cfb3a51', 'title': 'Alarmes ocorridos'}
            list_reply = interactive.get("list_reply")
            unique_id = list_reply.get("id", "")
            m.text = row_text_from_list_reply(list_reply)
            m.unique_id = unique_id.split("+")[0]

        elif interactive.get("type") == "button_reply":
            # {'type': 'button_reply', 'button_reply': {'id': 'nao', 'title': 'Não'}}

            button_reply = interactive.get("button_reply")
            m.text = button_reply.get("title")
            unique_id = button_reply.get("id", "")
            m.unique_id = unique_id.split("+")[0]

        elif interactive.get("type") == "nfm_reply":
            # Resposta de WhatsApp Flow (mensagem interactive type=flow).
            # {
            #   "type": "nfm_reply",
            #   "nfm_reply": {
            #     "response_json": "{\"plano\":\"anual\",\"dia_vencimento\":\"10\",\"flow_token\":\"...\"}",
            #     "body": "Form submitted",
            #     "name": "flow"
            #   }
            # }
            nfm_reply = interactive.get("nfm_reply") or {}
            m.text = nfm_reply.get("body") or "Flow submitted"
            m.flow_response_json = nfm_reply.get("response_json")
            # flow_token vem dentro do response_json (echoed pelo Meta a partir do envio).
            try:
                import json as _json

                parsed = _json.loads(nfm_reply.get("response_json") or "{}")
                m.flow_token = parsed.get("flow_token")
            except (ValueError, TypeError):
                m.flow_token = None

    elif m.msg_type == "button":
        # Resposta de botão de TEMPLATE. A correlação é pela mensagem RESPONDIDA
        # (context.id) — não pelo id deste clique (infos["id"]). O context.id é o
        # wamid do template enviado, gravado em TemplateMessageIdRel no send. E
        # load() devolve o registro: usamos o .messageid (o unique_id do alarme).
        button_info = infos.get("button", {})
        m.text = button_info.get("text", "")
        ctx_id = (infos.get("context") or {}).get("id")
        rel = TemplateMessageIdRel.load(ctx_id) if ctx_id else None
        m.unique_id = rel.messageid if rel else None

    elif m.msg_type == "image":
        image_info = infos.get("image", {})
        m.image_id = image_info.get("id")
        m.image_mime = image_info.get("mime_type")
        m.text = image_info.get("caption", "")

    elif m.msg_type == "document":
        doc_info = infos.get("document", {})
        m.document_id = doc_info.get("id")
        m.document_mime = doc_info.get("mime_type")
        m.text = doc_info.get("caption", "")
        m.file_name = doc_info.get("filename", "")

    elif m.msg_type == "video":
        video_info = infos.get("video", {})
        m.video_id = video_info.get("id")
        m.video_mime = video_info.get("mime_type")
        m.text = video_info.get("caption") or infos.get("caption")

    elif m.msg_type == "audio":
        audio_info = infos.get("audio", {})
        m.audio_id = audio_info.get("id")
        m.audio_mime = audio_info.get("mime_type")

    elif m.msg_type == "sticker":
        sticker_info = infos.get("sticker", {})
        m.sticker_id = sticker_info.get("id")
        m.sticker_mime = sticker_info.get("mime_type")
        m.sticker_animated = sticker_info.get("animated", False)

    elif m.msg_type == "reaction":
        # Reação (emoji) a uma mensagem anterior. reacted_wamid = a mensagem
        # reagida; emoji vazio quando o usuário REMOVE a reação.
        reaction_info = infos.get("reaction", {})
        m.reaction_emoji = reaction_info.get("emoji")
        m.reacted_wamid = reaction_info.get("message_id")
        m.text = reaction_info.get("emoji")

    elif m.msg_type == "location":
        loc = infos.get("location", {})
        m.latitude = loc.get("latitude")
        m.longitude = loc.get("longitude")
        m.location_name = loc.get("name")
        m.location_address = loc.get("address")

    elif m.msg_type == "contacts":
        m.contacts = infos.get("contacts", [])

    m.chat_id = m.msisdn
    m.channel = infos.get("phone_number_channel")

    return m


def send_typing_indicator(message_id, channel):
    """
    Envia indicador de 'digitando' para o usuário.
    O typing indicator dura até 25 segundos ou até enviar a resposta.
    Também marca a mensagem como lida automaticamente.
    """
    WAPP_NUMBER_ID = channel
    META_API_KEY = config.APIS_AVAILABLE.get(channel, "")
    url = f"{config.META_BASE_URL}/{WAPP_NUMBER_ID}/messages"
    data = {
        "messaging_product": "whatsapp",
        "status": "read",
        "message_id": message_id,
        "typing_indicator": {"type": "text"},
    }
    HEADERS = {
        "Authorization": f"Bearer {META_API_KEY}",
        "Content-Type": "application/json",
    }
    try:
        response = meta_http.post_idempotente(url, headers=HEADERS, json=data)
        response.raise_for_status()
    except Exception as e:
        log.error("typing_indicator_failed", error=str(e), message_id=message_id)


def mark_message_read(message_id, channel):
    """Marca a mensagem como lida no WhatsApp"""
    WAPP_NUMBER_ID = channel
    META_API_KEY = config.APIS_AVAILABLE.get(channel, "")
    url = f"{config.META_BASE_URL}/{WAPP_NUMBER_ID}/messages"
    data = {
        "messaging_product": "whatsapp",
        "status": "read",
        "message_id": message_id,
    }
    HEADERS = {
        "Authorization": f"Bearer {META_API_KEY}",
        "Content-Type": "application/json",
    }
    # NÃO persiste nada aqui: marcar como lida é uma ação outbound pra API da
    # Meta, não uma mensagem. Gravar um MessageWpp com msisdn=channel (o
    # phone_number_id) criava uma "conversa fantasma" keyed no número da Z1,
    # cheia de payloads de read (sem texto). O read dos nossos envios já é
    # rastreado pelo webhook de statuses → MessageWpp.update_status_by_wamid.
    try:
        response = meta_http.post_idempotente(url, headers=HEADERS, json=data)
        response.raise_for_status()
    except Exception as e:
        log.error("mark_read_failed", error=str(e), message_id=message_id)


def send_reaction(channel, phone_number, message_id, emoji):
    """Reage com um emoji a uma mensagem RECEBIDA do usuário.

    É o ACK mais barato que existe no WhatsApp: reação é o único tipo de
    mensagem de serviço que a Meta não cobra desde 01/10/2026 — e, diferente
    das outras, não consome a cota de 1.000 mensagens de serviço gratuitas por
    número/mês. Onde a resposta do bot é só "recebi", reagir substitui uma
    mensagem de texto cobrada.

    `message_id` é o wamid da mensagem do usuário (`Message.wamid`). Emoji
    vazio REMOVE a reação.

    Retorna True quando a Meta aceitou o envio. O POST aceito não garante que
    a reação apareça: mensagem com mais de 30 dias, apagada, ou que já é uma
    reação falham DEPOIS, como erro 131009 no webhook de statuses. Então quem
    depende do ACK tem que ter um texto de reserva para o False — e aceitar
    que o 131009 passa calado.
    """
    channel = _resolve_channel(channel)
    if not message_id:
        # Sem wamid não há o que reagir: o chamador não tinha o id da
        # mensagem recebida. Devolve False pra ele mandar o texto, em vez de
        # gastar um POST que a Meta recusaria.
        log.warning("send_reaction_sem_wamid", phone=phone_number, emoji=emoji)
        return False

    WAPP_NUMBER_ID = channel
    META_API_KEY = config.APIS_AVAILABLE.get(channel, "")
    log.info(f"Sending reaction {emoji} to {phone_number} on {message_id}")
    wamid = None
    data = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": phone_number,
        "type": "reaction",
        "reaction": {
            "message_id": message_id,
            "emoji": emoji,
        },
    }
    ok = False
    try:
        url = f"{config.META_BASE_URL}/{WAPP_NUMBER_ID}/messages"
        HEADERS = {
            "Authorization": f"Bearer {META_API_KEY}",
            "Content-Type": "application/json",
        }
        response = meta_http.post(url, headers=HEADERS, json=data)
        response.raise_for_status()
        response_json = response.json()

        if "messages" in response_json and len(response_json["messages"]) > 0:
            wamid = response_json["messages"][0].get("id")
            data["id"] = wamid
        ok = True

    except Exception as e:
        log.error(
            "send_reaction_error",
            error=str(e),
            phone=phone_number,
            emoji=emoji,
            message_id=message_id,
            response=getattr(getattr(e, "response", None), "text", ""),
        )

    finally:
        # Grava como as outras mensagens: reação tem wamid e webhook de status
        # próprios, então é mensagem — ao contrário do mark_message_read, que
        # é só uma ação de leitura.
        MessageWpp(data, phone_number, channel, wamid=wamid, status="sent")

    return ok


def send_location(channel, phone_number, latitude, longitude, name, address):
    """Envia uma localização para o WhatsApp"""
    WAPP_NUMBER_ID = channel
    url = f"{config.META_BASE_URL}/{WAPP_NUMBER_ID}/messages"
    META_API_KEY = config.APIS_AVAILABLE.get(channel, "")
    data = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": phone_number,
        "type": "location",
        "location": {
            "latitude": latitude,
            "longitude": longitude,
            "name": name,
            "address": address,
        },
    }
    HEADERS = {
        "Authorization": f"Bearer {META_API_KEY}",
        "Content-Type": "application/json",
    }
    wamid = None
    try:
        response = meta_http.post(url, headers=HEADERS, json=data)
        response.raise_for_status()
        response_json = response.json()

        if "messages" in response_json and len(response_json["messages"]) > 0:
            wamid = response_json["messages"][0].get("id")
            data["id"] = wamid

    except Exception as e:
        log.error(
            "send_location_error",
            error=str(e),
            phone=phone_number,
            response=getattr(getattr(e, "response", None), "text", ""),
        )

    finally:
        MessageWpp(data, phone_number, channel, wamid=wamid, status="sent")


def retrieve_media(channel, media_id):
    """Retorna o media do WhatsApp"""
    WAPP_NUMBER_ID = channel
    url = f"{config.META_BASE_URL}/{media_id}?phone_number_id={WAPP_NUMBER_ID}"
    log.info(f"url: {url}")
    META_API_KEY = config.APIS_AVAILABLE.get(channel, "")
    HEADERS = {
        "Authorization": f"Bearer {META_API_KEY}",
    }
    try:
        response = meta_http.get(url, headers=HEADERS, timeout=(meta_http.TIMEOUT_S, 30))
        response.raise_for_status()
        return response.json()
    except Exception as e:
        log.error(
            "retrieve_media_error",
            error=str(e),
            media_id=media_id,
            response=getattr(getattr(e, "response", None), "text", ""),
        )


def media_download(channel, url):
    """Retorna o media do WhatsApp"""
    # WAPP_NUMBER_ID = channel
    META_API_KEY = config.APIS_AVAILABLE.get(channel, "")
    HEADERS = {
        "Authorization": f"Bearer {META_API_KEY}",
    }

    try:
        response = meta_http.get(url, headers=HEADERS, timeout=(meta_http.TIMEOUT_S, 30))
        response.raise_for_status()
        return response.content
    except Exception as e:
        log.error("media_download_error", error=str(e), response=getattr(getattr(e, "response", None), "text", ""))


def location_request(channel, phone_number, msg):
    log.info(f"Sending location request to {phone_number}")
    WAPP_NUMBER_ID = channel
    url = f"{config.META_BASE_URL}/{WAPP_NUMBER_ID}/messages"
    META_API_KEY = config.APIS_AVAILABLE.get(channel, "")
    try:
        data = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "type": "interactive",
            "to": phone_number,
            "interactive": {
                "type": "location_request_message",
                "body": {"text": msg},
                "action": {"name": "send_location"},
            },
        }
        HEADERS = {
            "Authorization": f"Bearer {META_API_KEY}",
            "Content-Type": "application/json",
        }

        response = meta_http.post(url, headers=HEADERS, json=data)
        response.raise_for_status()

    except Exception as e:
        log.error(
            "location_request_error",
            error=str(e),
            phone=phone_number,
            response=getattr(getattr(e, "response", None), "text", ""),
        )

    finally:
        # Sempre salva a tentativa de envio no banco
        log.info("""Salvando mensagem no banco de dados""")


def send_buttons(channel, phone_number, message, buttons, footer_text="Escolha uma opção"):
    channel = _resolve_channel(channel)
    WAPP_NUMBER_ID = channel
    META_API_KEY = config.APIS_AVAILABLE.get(channel, "")
    log.info(f"Sending buttons message to {phone_number}: {message}")
    log.info(f"buttons: {buttons}")
    buttons_payload = []
    for i, button in enumerate(buttons):
        if isinstance(button, str):
            btn_id = f"btn_{i}"
            btn_title = button[:20]  # limite de 20 chars da API Meta
        else:
            btn_id = button.get("id", f"btn_{i}")
            btn_title = button.get("title", "")[:20]
        buttons_payload.append(
            {
                "type": "reply",
                "reply": {
                    "id": btn_id,
                    "title": btn_title,
                },
            }
        )

    wamid = None
    data = None
    try:
        url = f"{config.META_BASE_URL}/{WAPP_NUMBER_ID}/messages"
        data = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": phone_number,
            "type": "interactive",
            "interactive": {
                "type": "button",
                "body": {"text": message},
                "footer": {"text": footer_text},
                "action": {"buttons": buttons_payload},
            },
        }
        HEADERS = {
            "Authorization": f"Bearer {META_API_KEY}",
            "Content-Type": "application/json",
        }
        response = meta_http.post(url, headers=HEADERS, json=data)
        response.raise_for_status()
        response_json = response.json()

        if "messages" in response_json and len(response_json["messages"]) > 0:
            wamid = response_json["messages"][0].get("id")
            data["id"] = wamid

    except Exception as e:
        log.error(
            "send_buttons_error",
            error=str(e),
            phone=phone_number,
            response=getattr(getattr(e, "response", None), "text", ""),
        )

    finally:
        if data:
            MessageWpp(data, phone_number, channel, wamid=wamid, status="sent")

    # Quem enviou uma pergunta com botões precisa do wamid para reconhecer o
    # clique depois (Message.replied_wamid). None quando o envio falhou.
    return wamid


def send_list(
    channel,
    phone_number,
    message,
    rows,
    footer_text="Escolha uma opção",
    button_text="Escolher",
    section_title=None,
):
    # button_text / footer_text / section_title são textos de UI da lista.
    # Defaults em PT por retrocompat; o app (presenter) passa traduzidos por
    # idioma. A lib não decide idioma — só transporta o que recebe.
    WAPP_NUMBER_ID = channel
    META_API_KEY = config.APIS_AVAILABLE.get(channel, "")
    log.info(f"Sending list message to {phone_number}: {message}")
    # Meta limita lista interativa a 10 rows; título da linha em list_rows_payload.
    # Defensivo: trunca pra não dar 400 da API. Caller deve idealmente
    # cuidar disso e avisar o user que a lista foi truncada.
    META_LIST_MAX_ROWS = 10
    if len(rows) > META_LIST_MAX_ROWS:
        log.warning(
            "send_list truncando rows acima do limite Meta",
            total=len(rows),
            cap=META_LIST_MAX_ROWS,
            phone=phone_number,
        )
        rows = rows[:META_LIST_MAX_ROWS]
    buttons_payload = list_rows_payload(rows)

    wamid = None
    data = None
    try:
        url = f"{config.META_BASE_URL}/{WAPP_NUMBER_ID}/messages"
        data = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": phone_number,
            "type": "interactive",
            "interactive": {
                "type": "list",
                "body": {"text": message},
                "footer": {"text": footer_text},
                "action": {
                    "button": button_text,
                    "sections": [{"title": section_title or footer_text, "rows": buttons_payload}],
                },
            },
        }
        HEADERS = {
            "Authorization": f"Bearer {META_API_KEY}",
            "Content-Type": "application/json",
        }
        response = meta_http.post(url, headers=HEADERS, json=data)
        response.raise_for_status()
        response_json = response.json()

        if "messages" in response_json and len(response_json["messages"]) > 0:
            wamid = response_json["messages"][0].get("id")
            data["id"] = wamid

    except Exception as e:
        log.error(
            "send_list_error",
            error=str(e),
            phone=phone_number,
            response=getattr(getattr(e, "response", None), "text", ""),
        )

    finally:
        if data:
            MessageWpp(data, phone_number, channel, wamid=wamid, status="sent")


def send_text_message(phone_number, channel, message):
    channel = _resolve_channel(channel)
    WAPP_NUMBER_ID = channel
    META_API_KEY = config.APIS_AVAILABLE.get(channel, "")
    log.info(f"Sending text message to {phone_number}: {message}")
    wamid = None
    try:
        url = f"{config.META_BASE_URL}/{WAPP_NUMBER_ID}/messages"
        data = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": phone_number,
            "type": "text",
            "text": {
                "body": message,
            },
        }
        HEADERS = {
            "Authorization": f"Bearer {META_API_KEY}",
            "Content-Type": "application/json",
        }
        response = meta_http.post(url, headers=HEADERS, json=data)
        response.raise_for_status()
        response_json = response.json()

        if "messages" in response_json and len(response_json["messages"]) > 0:
            wamid = response_json["messages"][0].get("id")
            data["id"] = wamid

    except Exception as e:
        log.error(
            "send_text_message_error",
            error=str(e),
            phone=phone_number,
            response=getattr(getattr(e, "response", None), "text", ""),
        )

    finally:
        MessageWpp(data, phone_number, channel, wamid=wamid, status="sent")


def send_text_message_by_bsuid(bsuid, channel, message):
    """Envia texto usando o BSUID (Business-Scoped User ID) no campo
    `recipient`, em vez do telefone no `to`. Usar quando só houver o BSUID —
    a Meta parou de mandar o número (rollout de usernames). Método separado
    de propósito: não toca o send_text_message por telefone, pra não quebrar
    os fluxos existentes. Ver doc Meta business-scoped-user-ids.

    O BSUID é a chave de identidade gravada em messages_wpp (a correlação
    BSUID<->telefone e a exibição são resolvidas na leitura)."""
    channel = _resolve_channel(channel)
    WAPP_NUMBER_ID = channel
    META_API_KEY = config.APIS_AVAILABLE.get(channel, "")
    log.info(f"Sending text message to BSUID {bsuid}: {message}")
    wamid = None
    data = None
    try:
        url = f"{config.META_BASE_URL}/{WAPP_NUMBER_ID}/messages"
        data = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "recipient": bsuid,
            "type": "text",
            "text": {
                "body": message,
            },
        }
        HEADERS = {
            "Authorization": f"Bearer {META_API_KEY}",
            "Content-Type": "application/json",
        }
        response = meta_http.post(url, headers=HEADERS, json=data)
        response.raise_for_status()
        response_json = response.json()

        if "messages" in response_json and len(response_json["messages"]) > 0:
            wamid = response_json["messages"][0].get("id")
            data["id"] = wamid

    except Exception as e:
        log.error(
            "send_text_message_by_bsuid_error",
            error=str(e),
            bsuid=bsuid,
            response=getattr(getattr(e, "response", None), "text", ""),
        )

    finally:
        if data:
            # O BSUID é a chave de identidade da conversa.
            MessageWpp(data, bsuid, channel, wamid=wamid, status="sent")


def _template_components(values_payload, header_image=None, header_video_id=None):
    """Componentes do template. A midia do header NAO precisa de aprovacao (so a
    estrutura do template e), entao pode ser diferente a cada envio.

    `header_image` e URL publica. `header_video_id` e um MEDIA ID ja carregado
    na Meta — video, ao contrario de imagem, nao vai por link: o video de alarme
    mostra dados da granja do cliente, e uma URL publica ficaria legivel por
    qualquer um que a tivesse. O media id e escopado ao numero que o enviou.

    Sem nenhuma das duas o payload fica identico ao de antes."""
    components = []
    midia = None
    if header_video_id:
        midia = {"type": "video", "video": {"id": header_video_id}}
    elif header_image:
        midia = {"type": "image", "image": {"link": header_image}}
    if midia:
        components.append({"type": "header", "parameters": [midia]})
    components.append({"type": "body", "parameters": values_payload})
    return components


def send_template_by_bsuid(bsuid, channel, template_id, values, messageid=None, header_image=None, header_video_id=None):
    """Como send_template, mas endereça pelo BSUID (campo `recipient`) em vez
    do telefone (`to`). Usar quando o destinatário só tem BSUID. O BSUID é a
    chave de identidade gravada em messages_wpp."""
    channel = _resolve_channel(channel)
    WAPP_NUMBER_ID = channel
    META_API_KEY = config.APIS_AVAILABLE.get(channel, "")
    log.info(f"Sending template to BSUID {bsuid}: {template_id}")
    values_payload = []
    for value in values:
        values_payload.append({"type": "text", "text": value})

    wamid = None
    data = None
    try:
        url = f"{config.META_BASE_URL}/{WAPP_NUMBER_ID}/messages"
        data = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "recipient": bsuid,
            "type": "template",
            "template": {
                "name": template_id,
                "language": {"code": "pt_BR"},
                "components": _template_components(values_payload, header_image, header_video_id),
            },
        }
        HEADERS = {
            "Authorization": f"Bearer {META_API_KEY}",
            "Content-Type": "application/json",
        }
        response = meta_http.post(url, headers=HEADERS, json=data)
        response.raise_for_status()
        response_json = response.json()

        if "messages" in response_json and len(response_json["messages"]) > 0:
            wamid = response_json["messages"][0].get("id")
            data["id"] = wamid

            if messageid:
                TemplateMessageIdRel(messageid, wamid)

    except Exception as e:
        log.error(
            "send_template_by_bsuid_error",
            error=str(e),
            bsuid=bsuid,
            response=getattr(getattr(e, "response", None), "text", ""),
        )

    finally:
        if data:
            MessageWpp(data, bsuid, channel, wamid=wamid, status="sent")


def send_buttons_by_bsuid(bsuid, channel, message, buttons, footer_text="Escolha uma opção"):
    """Como send_buttons, mas endereça pelo BSUID (campo `recipient`). O BSUID
    é a chave de identidade gravada em messages_wpp."""
    channel = _resolve_channel(channel)
    WAPP_NUMBER_ID = channel
    META_API_KEY = config.APIS_AVAILABLE.get(channel, "")
    log.info(f"Sending buttons to BSUID {bsuid}: {message}")
    buttons_payload = []
    for i, button in enumerate(buttons):
        if isinstance(button, str):
            btn_id = f"btn_{i}"
            btn_title = button[:20]  # limite de 20 chars da API Meta
        else:
            btn_id = button.get("id", f"btn_{i}")
            btn_title = button.get("title", "")[:20]
        buttons_payload.append(
            {
                "type": "reply",
                "reply": {
                    "id": btn_id,
                    "title": btn_title,
                },
            }
        )

    wamid = None
    data = None
    try:
        url = f"{config.META_BASE_URL}/{WAPP_NUMBER_ID}/messages"
        data = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "recipient": bsuid,
            "type": "interactive",
            "interactive": {
                "type": "button",
                "body": {"text": message},
                "footer": {"text": footer_text},
                "action": {"buttons": buttons_payload},
            },
        }
        HEADERS = {
            "Authorization": f"Bearer {META_API_KEY}",
            "Content-Type": "application/json",
        }
        response = meta_http.post(url, headers=HEADERS, json=data)
        response.raise_for_status()
        response_json = response.json()

        if "messages" in response_json and len(response_json["messages"]) > 0:
            wamid = response_json["messages"][0].get("id")
            data["id"] = wamid

    except Exception as e:
        log.error(
            "send_buttons_by_bsuid_error",
            error=str(e),
            bsuid=bsuid,
            response=getattr(getattr(e, "response", None), "text", ""),
        )

    finally:
        if data:
            MessageWpp(data, bsuid, channel, wamid=wamid, status="sent")

    return wamid


def send_image(channel, phone_number, message, image_url):

    WAPP_NUMBER_ID = channel
    META_API_KEY = config.APIS_AVAILABLE.get(channel, "")
    log.info(f"Sending image message to {phone_number}: {message} - image_url: {image_url}")
    wamid = None
    try:
        url = f"{config.META_BASE_URL}/{WAPP_NUMBER_ID}/messages"
        data = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": phone_number,
            "type": "image",
            "image": {"link": image_url, "caption": message},
        }
        HEADERS = {
            "Authorization": f"Bearer {META_API_KEY}",
            "Content-Type": "application/json",
        }
        response = meta_http.post(url, headers=HEADERS, json=data)
        response.raise_for_status()
        response_json = response.json()

        if "messages" in response_json and len(response_json["messages"]) > 0:
            wamid = response_json["messages"][0].get("id")
            data["id"] = wamid

    except Exception as e:
        log.error(
            "send_image_error",
            error=str(e),
            phone=phone_number,
            response=getattr(getattr(e, "response", None), "text", ""),
        )

    finally:
        MessageWpp(data, phone_number, channel, wamid=wamid, status="sent")


def send_image_upload(channel, phone_number, message, file_path, public_url=None):
    """
    Envia imagem via upload direto para Meta (mais confiável que link).

    1. Faz upload do arquivo para Media API
    2. Envia mensagem com o media_id

    `public_url` não vai para a Meta: é gravada em messages_wpp como
    `media_public_url` para o chat de atendimento conseguir EXIBIR a imagem.
    Sem ela o front só tem o media_id, que exige token da Meta, e mostra
    "Imagem indisponível" — mesmo padrão já usado no send_video.
    """
    WAPP_NUMBER_ID = channel
    META_API_KEY = config.APIS_AVAILABLE.get(channel, "")
    log.info(f"Uploading image to Meta: {file_path}")
    wamid = None
    data = {}

    try:
        # 1. Upload do arquivo
        upload_url = f"{config.META_BASE_URL}/{WAPP_NUMBER_ID}/media"
        headers = {"Authorization": f"Bearer {META_API_KEY}"}

        with open(file_path, "rb") as f:
            files = {
                "file": (file_path.split("/")[-1], f, "image/png"),
            }
            form_data = {
                "messaging_product": "whatsapp",
                "type": "image/png",
            }
            upload_response = meta_http.post_idempotente(upload_url, headers=headers, files=files, data=form_data, timeout=(meta_http.TIMEOUT_S, 60))
            upload_response.raise_for_status()
            upload_json = upload_response.json()

        media_id = upload_json.get("id")
        if not media_id:
            log.error(f"Falha no upload da imagem: {upload_json}")
            # Fallback para link
            return send_image(
                channel,
                phone_number,
                message,
                public_url or f"https://img.monitora.pro/space/{file_path.split('/')[-1]}",
            )

        # 2. Envia mensagem com media_id
        msg_url = f"{config.META_BASE_URL}/{WAPP_NUMBER_ID}/messages"
        data = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": phone_number,
            "type": "image",
            "image": {"id": media_id, "caption": message},
        }
        headers = {
            "Authorization": f"Bearer {META_API_KEY}",
            "Content-Type": "application/json",
        }
        response = meta_http.post(msg_url, headers=headers, json=data)
        response.raise_for_status()
        response_json = response.json()

        if "messages" in response_json and len(response_json["messages"]) > 0:
            wamid = response_json["messages"][0].get("id")
            data["id"] = wamid

    except Exception as e:
        log.error(
            "send_image_upload_error",
            error=str(e),
            phone=phone_number,
            response=getattr(getattr(e, "response", None), "text", ""),
        )
        # Fallback para link
        return send_image(
            channel,
            phone_number,
            message,
            public_url or f"https://img.monitora.pro/space/{file_path.split('/')[-1]}",
        )

    finally:
        if data:
            if public_url:
                data["media_public_url"] = public_url
            MessageWpp(data, phone_number, channel, wamid=wamid, status="sent")


def send_audio(channel, phone_number, audio_url):
    """Envia áudio via WhatsApp Business API."""
    WAPP_NUMBER_ID = channel
    META_API_KEY = config.APIS_AVAILABLE.get(channel, "")
    log.info(f"Sending audio message to {phone_number} - audio_url: {audio_url}")
    wamid = None
    try:
        url = f"{config.META_BASE_URL}/{WAPP_NUMBER_ID}/messages"
        data = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": phone_number,
            "type": "audio",
            "audio": {"link": audio_url},
        }
        HEADERS = {
            "Authorization": f"Bearer {META_API_KEY}",
            "Content-Type": "application/json",
        }
        response = meta_http.post(url, headers=HEADERS, json=data)
        response.raise_for_status()
        response_json = response.json()

        if "messages" in response_json and len(response_json["messages"]) > 0:
            wamid = response_json["messages"][0].get("id")
            data["id"] = wamid

    except Exception as e:
        log.error(
            "send_audio_error",
            error=str(e),
            phone=phone_number,
            response=getattr(getattr(e, "response", None), "text", ""),
        )

    finally:
        MessageWpp(data, phone_number, channel, wamid=wamid, status="sent")


def send_document(channel, phone_number, message, document_url):
    """Envia documento (XLSX, PDF, etc) via WhatsApp Business API."""
    WAPP_NUMBER_ID = channel
    META_API_KEY = config.APIS_AVAILABLE.get(channel, "")
    file_name = document_url.split("/")[-1]
    log.info(f"Sending document message to {phone_number}: {message} - url: {document_url}")
    wamid = None
    try:
        url = f"{config.META_BASE_URL}/{WAPP_NUMBER_ID}/messages"
        data = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": phone_number,
            "type": "document",
            "document": {
                "link": document_url,
                "caption": message,
                "filename": file_name,
            },
        }
        HEADERS = {
            "Authorization": f"Bearer {META_API_KEY}",
            "Content-Type": "application/json",
        }
        response = meta_http.post(url, headers=HEADERS, json=data)
        response.raise_for_status()
        response_json = response.json()

        if "messages" in response_json and len(response_json["messages"]) > 0:
            wamid = response_json["messages"][0].get("id")
            data["id"] = wamid

    except Exception as e:
        log.error(
            "send_document_error",
            error=str(e),
            phone=phone_number,
            response=getattr(getattr(e, "response", None), "text", ""),
        )

    finally:
        MessageWpp(data, phone_number, channel, wamid=wamid, status="sent")


def send_document_upload(channel, phone_number, message, file_path, mime="application/pdf"):
    """Envia documento (PDF, XLSX) via UPLOAD direto para a Meta (media_id).

    Análogo a send_image_upload: o arquivo NÃO precisa estar numa URL pública —
    sobe pra Media API e envia pelo media_id. Use para conteúdo privado (ex.:
    relatório com dados do produtor) que não deve ficar hospedado publicamente.

    1. Upload do arquivo para a Media API -> media_id
    2. Envia a mensagem 'document' com o media_id
    """
    WAPP_NUMBER_ID = channel
    META_API_KEY = config.APIS_AVAILABLE.get(channel, "")
    file_name = file_path.split("/")[-1]
    log.info(f"Uploading document to Meta: {file_path}")
    wamid = None
    data = {}

    try:
        # 1. Upload do arquivo
        upload_url = f"{config.META_BASE_URL}/{WAPP_NUMBER_ID}/media"
        headers = {"Authorization": f"Bearer {META_API_KEY}"}

        with open(file_path, "rb") as f:
            files = {
                "file": (file_name, f, mime),
            }
            form_data = {
                "messaging_product": "whatsapp",
                "type": mime,
            }
            upload_response = meta_http.post_idempotente(upload_url, headers=headers, files=files, data=form_data, timeout=(meta_http.TIMEOUT_S, 60))
            upload_response.raise_for_status()
            upload_json = upload_response.json()

        media_id = upload_json.get("id")
        if not media_id:
            log.error(f"Falha no upload do documento: {upload_json}")
            return

        # 2. Envia mensagem com media_id
        msg_url = f"{config.META_BASE_URL}/{WAPP_NUMBER_ID}/messages"
        data = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": phone_number,
            "type": "document",
            "document": {"id": media_id, "caption": message, "filename": file_name},
        }
        headers = {
            "Authorization": f"Bearer {META_API_KEY}",
            "Content-Type": "application/json",
        }
        response = meta_http.post(msg_url, headers=headers, json=data)
        response.raise_for_status()
        response_json = response.json()

        if "messages" in response_json and len(response_json["messages"]) > 0:
            wamid = response_json["messages"][0].get("id")
            data["id"] = wamid

    except Exception as e:
        log.error(
            "send_document_upload_error",
            error=str(e),
            phone=phone_number,
            response=getattr(getattr(e, "response", None), "text", ""),
        )

    finally:
        MessageWpp(data, phone_number, channel, wamid=wamid, status="sent")


def send_contacts(channel, phone_number, contacts):
    """
    Envia contatos via WhatsApp Business API.

    Args:
        channel: ID do número WhatsApp Business
        phone_number: Número do destinatário
        contacts: Lista de contatos no formato:
            [{"name": {"formatted_name": "Nome"}, "phones": [{"phone": "+5548988331991"}]}]
    """
    WAPP_NUMBER_ID = channel
    META_API_KEY = config.APIS_AVAILABLE.get(channel, "")
    log.info(f"Sending contacts to {phone_number}: {contacts}")
    wamid = None
    data = None
    try:
        url = f"{config.META_BASE_URL}/{WAPP_NUMBER_ID}/messages"
        data = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": phone_number,
            "type": "contacts",
            "contacts": contacts,
        }
        HEADERS = {
            "Authorization": f"Bearer {META_API_KEY}",
            "Content-Type": "application/json",
        }
        response = meta_http.post(url, headers=HEADERS, json=data)
        response.raise_for_status()
        response_json = response.json()

        if "messages" in response_json and len(response_json["messages"]) > 0:
            wamid = response_json["messages"][0].get("id")
            data["id"] = wamid

    except Exception as e:
        log.error(
            "send_contacts_error",
            error=str(e),
            phone=phone_number,
            response=getattr(getattr(e, "response", None), "text", ""),
        )

    finally:
        if data:
            MessageWpp(data, phone_number, channel, wamid=wamid, status="sent")


# --- Variantes por BSUID das mensagens de conteúdo. Endereçam pelo campo
# `recipient` (BSUID) em vez de `to` (telefone) e gravam a conversa pelo BSUID
# (chave de identidade). Migração BSUID: abandonar o endereçamento por telefone.


def send_list_by_bsuid(
    bsuid,
    channel,
    message,
    rows,
    footer_text="Escolha uma opção",
    button_text="Escolher",
    section_title=None,
):
    """Como send_list, mas endereça pelo BSUID (campo `recipient`)."""
    WAPP_NUMBER_ID = channel
    META_API_KEY = config.APIS_AVAILABLE.get(channel, "")
    log.info(f"Sending list to BSUID {bsuid}: {message}")
    META_LIST_MAX_ROWS = 10
    if len(rows) > META_LIST_MAX_ROWS:
        log.warning(
            "send_list_by_bsuid truncando rows acima do limite Meta",
            total=len(rows),
            cap=META_LIST_MAX_ROWS,
            bsuid=bsuid,
        )
        rows = rows[:META_LIST_MAX_ROWS]
    buttons_payload = list_rows_payload(rows)

    wamid = None
    data = None
    try:
        url = f"{config.META_BASE_URL}/{WAPP_NUMBER_ID}/messages"
        data = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "recipient": bsuid,
            "type": "interactive",
            "interactive": {
                "type": "list",
                "body": {"text": message},
                "footer": {"text": footer_text},
                "action": {
                    "button": button_text,
                    "sections": [{"title": section_title or footer_text, "rows": buttons_payload}],
                },
            },
        }
        HEADERS = {
            "Authorization": f"Bearer {META_API_KEY}",
            "Content-Type": "application/json",
        }
        response = meta_http.post(url, headers=HEADERS, json=data)
        response.raise_for_status()
        response_json = response.json()

        if "messages" in response_json and len(response_json["messages"]) > 0:
            wamid = response_json["messages"][0].get("id")
            data["id"] = wamid

    except Exception as e:
        log.error(
            "send_list_by_bsuid_error",
            error=str(e),
            bsuid=bsuid,
            response=getattr(getattr(e, "response", None), "text", ""),
        )

    finally:
        if data:
            MessageWpp(data, bsuid, channel, wamid=wamid, status="sent")


def send_image_by_bsuid(bsuid, channel, message, image_url):
    """Como send_image, mas endereça pelo BSUID (campo `recipient`)."""
    WAPP_NUMBER_ID = channel
    META_API_KEY = config.APIS_AVAILABLE.get(channel, "")
    log.info(f"Sending image to BSUID {bsuid}: {message} - image_url: {image_url}")
    wamid = None
    data = None
    try:
        url = f"{config.META_BASE_URL}/{WAPP_NUMBER_ID}/messages"
        data = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "recipient": bsuid,
            "type": "image",
            "image": {"link": image_url, "caption": message},
        }
        HEADERS = {
            "Authorization": f"Bearer {META_API_KEY}",
            "Content-Type": "application/json",
        }
        response = meta_http.post(url, headers=HEADERS, json=data)
        response.raise_for_status()
        response_json = response.json()

        if "messages" in response_json and len(response_json["messages"]) > 0:
            wamid = response_json["messages"][0].get("id")
            data["id"] = wamid

    except Exception as e:
        log.error(
            "send_image_by_bsuid_error",
            error=str(e),
            bsuid=bsuid,
            response=getattr(getattr(e, "response", None), "text", ""),
        )

    finally:
        if data:
            MessageWpp(data, bsuid, channel, wamid=wamid, status="sent")


def send_image_upload_by_bsuid(bsuid, channel, message, file_path, public_url=None):
    """Como send_image_upload, mas endereça pelo BSUID. Fallback pro link via
    send_image_by_bsuid. `public_url` é gravada em messages_wpp como
    `media_public_url` (não vai pra Meta) pro chat exibir a imagem."""
    WAPP_NUMBER_ID = channel
    META_API_KEY = config.APIS_AVAILABLE.get(channel, "")
    log.info(f"Uploading image to Meta (BSUID {bsuid}): {file_path}")
    wamid = None
    data = {}
    try:
        upload_url = f"{config.META_BASE_URL}/{WAPP_NUMBER_ID}/media"
        headers = {"Authorization": f"Bearer {META_API_KEY}"}
        with open(file_path, "rb") as f:
            files = {"file": (file_path.split("/")[-1], f, "image/png")}
            form_data = {"messaging_product": "whatsapp", "type": "image/png"}
            upload_response = meta_http.post_idempotente(upload_url, headers=headers, files=files, data=form_data, timeout=(meta_http.TIMEOUT_S, 60))
            upload_response.raise_for_status()
            upload_json = upload_response.json()

        media_id = upload_json.get("id")
        if not media_id:
            log.error(f"Falha no upload da imagem: {upload_json}")
            return send_image_by_bsuid(
                bsuid,
                channel,
                message,
                public_url or f"https://img.monitora.pro/space/{file_path.split('/')[-1]}",
            )

        msg_url = f"{config.META_BASE_URL}/{WAPP_NUMBER_ID}/messages"
        data = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "recipient": bsuid,
            "type": "image",
            "image": {"id": media_id, "caption": message},
        }
        headers = {
            "Authorization": f"Bearer {META_API_KEY}",
            "Content-Type": "application/json",
        }
        response = meta_http.post(msg_url, headers=headers, json=data)
        response.raise_for_status()
        response_json = response.json()

        if "messages" in response_json and len(response_json["messages"]) > 0:
            wamid = response_json["messages"][0].get("id")
            data["id"] = wamid

    except Exception as e:
        log.error(
            "send_image_upload_by_bsuid_error",
            error=str(e),
            bsuid=bsuid,
            response=getattr(getattr(e, "response", None), "text", ""),
        )
        return send_image_by_bsuid(
            bsuid,
            channel,
            message,
            public_url or f"https://img.monitora.pro/space/{file_path.split('/')[-1]}",
        )

    finally:
        if data:
            if public_url:
                data["media_public_url"] = public_url
            MessageWpp(data, bsuid, channel, wamid=wamid, status="sent")


def send_audio_by_bsuid(bsuid, channel, audio_url):
    """Como send_audio, mas endereça pelo BSUID (campo `recipient`)."""
    WAPP_NUMBER_ID = channel
    META_API_KEY = config.APIS_AVAILABLE.get(channel, "")
    log.info(f"Sending audio to BSUID {bsuid} - audio_url: {audio_url}")
    wamid = None
    data = None
    try:
        url = f"{config.META_BASE_URL}/{WAPP_NUMBER_ID}/messages"
        data = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "recipient": bsuid,
            "type": "audio",
            "audio": {"link": audio_url},
        }
        HEADERS = {
            "Authorization": f"Bearer {META_API_KEY}",
            "Content-Type": "application/json",
        }
        response = meta_http.post(url, headers=HEADERS, json=data)
        response.raise_for_status()
        response_json = response.json()

        if "messages" in response_json and len(response_json["messages"]) > 0:
            wamid = response_json["messages"][0].get("id")
            data["id"] = wamid

    except Exception as e:
        log.error(
            "send_audio_by_bsuid_error",
            error=str(e),
            bsuid=bsuid,
            response=getattr(getattr(e, "response", None), "text", ""),
        )

    finally:
        if data:
            MessageWpp(data, bsuid, channel, wamid=wamid, status="sent")


def send_document_by_bsuid(bsuid, channel, message, document_url):
    """Como send_document, mas endereça pelo BSUID (campo `recipient`)."""
    WAPP_NUMBER_ID = channel
    META_API_KEY = config.APIS_AVAILABLE.get(channel, "")
    file_name = document_url.split("/")[-1]
    log.info(f"Sending document to BSUID {bsuid}: {message} - url: {document_url}")
    wamid = None
    data = None
    try:
        url = f"{config.META_BASE_URL}/{WAPP_NUMBER_ID}/messages"
        data = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "recipient": bsuid,
            "type": "document",
            "document": {
                "link": document_url,
                "caption": message,
                "filename": file_name,
            },
        }
        HEADERS = {
            "Authorization": f"Bearer {META_API_KEY}",
            "Content-Type": "application/json",
        }
        response = meta_http.post(url, headers=HEADERS, json=data)
        response.raise_for_status()
        response_json = response.json()

        if "messages" in response_json and len(response_json["messages"]) > 0:
            wamid = response_json["messages"][0].get("id")
            data["id"] = wamid

    except Exception as e:
        log.error(
            "send_document_by_bsuid_error",
            error=str(e),
            bsuid=bsuid,
            response=getattr(getattr(e, "response", None), "text", ""),
        )

    finally:
        if data:
            MessageWpp(data, bsuid, channel, wamid=wamid, status="sent")


def send_document_upload_by_bsuid(bsuid, channel, message, file_path, mime="application/pdf"):
    """Como send_document_upload, mas endereça pelo BSUID (campo `recipient`)."""
    WAPP_NUMBER_ID = channel
    META_API_KEY = config.APIS_AVAILABLE.get(channel, "")
    file_name = file_path.split("/")[-1]
    log.info(f"Uploading document to Meta (BSUID {bsuid}): {file_path}")
    wamid = None
    data = {}
    try:
        upload_url = f"{config.META_BASE_URL}/{WAPP_NUMBER_ID}/media"
        headers = {"Authorization": f"Bearer {META_API_KEY}"}
        with open(file_path, "rb") as f:
            files = {"file": (file_name, f, mime)}
            form_data = {"messaging_product": "whatsapp", "type": mime}
            upload_response = meta_http.post_idempotente(upload_url, headers=headers, files=files, data=form_data, timeout=(meta_http.TIMEOUT_S, 60))
            upload_response.raise_for_status()
            upload_json = upload_response.json()

        media_id = upload_json.get("id")
        if not media_id:
            log.error(f"Falha no upload do documento: {upload_json}")
            return

        msg_url = f"{config.META_BASE_URL}/{WAPP_NUMBER_ID}/messages"
        data = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "recipient": bsuid,
            "type": "document",
            "document": {"id": media_id, "caption": message, "filename": file_name},
        }
        headers = {
            "Authorization": f"Bearer {META_API_KEY}",
            "Content-Type": "application/json",
        }
        response = meta_http.post(msg_url, headers=headers, json=data)
        response.raise_for_status()
        response_json = response.json()

        if "messages" in response_json and len(response_json["messages"]) > 0:
            wamid = response_json["messages"][0].get("id")
            data["id"] = wamid

    except Exception as e:
        log.error(
            "send_document_upload_by_bsuid_error",
            error=str(e),
            bsuid=bsuid,
            response=getattr(getattr(e, "response", None), "text", ""),
        )

    finally:
        MessageWpp(data, bsuid, channel, wamid=wamid, status="sent")


def send_contacts_by_bsuid(bsuid, channel, contacts):
    """Como send_contacts, mas endereça pelo BSUID (campo `recipient`)."""
    WAPP_NUMBER_ID = channel
    META_API_KEY = config.APIS_AVAILABLE.get(channel, "")
    log.info(f"Sending contacts to BSUID {bsuid}: {contacts}")
    wamid = None
    data = None
    try:
        url = f"{config.META_BASE_URL}/{WAPP_NUMBER_ID}/messages"
        data = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "recipient": bsuid,
            "type": "contacts",
            "contacts": contacts,
        }
        HEADERS = {
            "Authorization": f"Bearer {META_API_KEY}",
            "Content-Type": "application/json",
        }
        response = meta_http.post(url, headers=HEADERS, json=data)
        response.raise_for_status()
        response_json = response.json()

        if "messages" in response_json and len(response_json["messages"]) > 0:
            wamid = response_json["messages"][0].get("id")
            data["id"] = wamid

    except Exception as e:
        log.error(
            "send_contacts_by_bsuid_error",
            error=str(e),
            bsuid=bsuid,
            response=getattr(getattr(e, "response", None), "text", ""),
        )

    finally:
        if data:
            MessageWpp(data, bsuid, channel, wamid=wamid, status="sent")


def send_flow_template(
    channel,
    msisdn,
    template_name,
    body_values,
    flow_token,
    flow_action_data=None,
    language_code="pt_BR",
    header_image_url=None,
):
    """Envia template com botão CTA do tipo Flow (uso típico: mensagem fria
    pra abrir um Flow de onboarding em quem ainda não está na janela 24h).

    Args:
        channel: phone_number_id da Meta (WAPP_NUMBER_ID)
        msisdn: telefone destinatário no formato internacional (ex: 5548...)
        template_name: nome do template aprovado na Meta (ex: "billing_setup_invitation")
        body_values: lista de strings p/ {{1}}, {{2}}, ... do body do template
        flow_token: identificador único da sessão — volta no nfm_reply pra correlação
        flow_action_data: dict opcional com dados iniciais passados ao Flow
            (acessíveis no JSON via ${data.<key>}). Ex: {"eta_name": "Schneider", "client_name": "João"}
        language_code: locale do template aprovado, default pt_BR

    Importante:
        - Template precisa estar APPROVED na Meta com botão tipo FLOW.
        - flow_action_data pode ser omitido se o Flow não declara `data` no WELCOME.
    """
    WAPP_NUMBER_ID = channel
    META_API_KEY = config.APIS_AVAILABLE.get(channel, "")
    log.info(f"Sending flow template '{template_name}' to {msisdn}, token={flow_token}")

    # Meta recusa template parameter com texto vazio (#131008). Caller deve
    # garantir valores não-vazios; aqui fica fallback "—" pra evitar 400.
    body_params = [{"type": "text", "text": (str(v).strip() or "—")} for v in body_values]
    flow_action = {"flow_token": flow_token}
    if flow_action_data:
        flow_action["flow_action_data"] = flow_action_data

    components = []
    if header_image_url:
        components.append(
            {
                "type": "header",
                "parameters": [{"type": "image", "image": {"link": header_image_url}}],
            }
        )
    components.append({"type": "body", "parameters": body_params})
    components.append(
        {
            "type": "button",
            "sub_type": "flow",
            "index": "0",
            "parameters": [{"type": "action", "action": flow_action}],
        }
    )

    wamid = None
    data = None
    try:
        url = f"{config.META_BASE_URL}/{WAPP_NUMBER_ID}/messages"
        data = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": msisdn,
            "type": "template",
            "template": {
                "name": template_name,
                "language": {"code": language_code},
                "components": components,
            },
        }
        HEADERS = {
            "Authorization": f"Bearer {META_API_KEY}",
            "Content-Type": "application/json",
        }
        response = meta_http.post(url, headers=HEADERS, json=data)
        response.raise_for_status()
        response_json = response.json()
        if "messages" in response_json and len(response_json["messages"]) > 0:
            wamid = response_json["messages"][0].get("id")
            data["id"] = wamid
    except Exception as e:
        log.error(
            "send_flow_template_error",
            error=str(e),
            phone=msisdn,
            template=template_name,
            flow_token=flow_token,
            response=getattr(getattr(e, "response", None), "text", ""),
        )
        return None
    finally:
        if data:
            MessageWpp(data, msisdn, channel, wamid=wamid, status="sent")
    return wamid


def send_flow(
    channel,
    msisdn,
    flow_id,
    flow_token,
    body_text,
    cta_text,
    screen=None,
    flow_action_data=None,
    header_text=None,
    footer_text=None,
):
    """Abre um Flow na janela de 24h JÁ ABERTA (interactive type=flow).

    Diferença para `send_flow_template`, que é o vizinho daqui: aquele manda o
    Flow dentro de um TEMPLATE aprovado, porque o destinatário está frio. Este
    responde a quem acabou de escrever — sem template, sem aprovação da Meta e
    sem custo de conversa. É o caminho do BSA: o visitante abre a janela ao
    mandar "REGISTRAR VISITA" lendo o QR do totem, e o Flow vai na resposta.

    Args:
        channel: phone_number_id da Meta
        msisdn: telefone do destinatário (internacional, sem +)
        flow_id: id do Flow PUBLICADO naquela WABA — o mesmo Flow tem id
            diferente em cada WABA, então isto é dado de configuração, não
            constante de código
        flow_token: correlaciona a resposta (volta no nfm_reply)
        body_text: o texto da mensagem que carrega o botão
        cta_text: o rótulo do botão (limite de 20 chars da Meta)
        screen: tela inicial. Omitido, o Flow abre na primeira
        flow_action_data: dados injetados na tela (`${data.<key>}`) — é o que
            permite a revisita chegar pré-preenchida, para a pessoa confirmar
            em vez de digitar
    """
    channel = _resolve_channel(channel)
    WAPP_NUMBER_ID = channel
    META_API_KEY = config.APIS_AVAILABLE.get(channel, "")
    log.info(f"Sending flow {flow_id} to {msisdn}, token={flow_token}")

    parameters = {
        "flow_message_version": "3",
        "flow_token": flow_token,
        "flow_id": str(flow_id),
        "flow_cta": (cta_text or "Abrir")[:20],
    }
    if screen:
        parameters["flow_action"] = "navigate"
        payload = {"screen": screen}
        if flow_action_data:
            payload["data"] = flow_action_data
        parameters["flow_action_payload"] = payload

    interactive = {
        "type": "flow",
        "body": {"text": body_text},
        "action": {"name": "flow", "parameters": parameters},
    }
    if header_text:
        interactive["header"] = {"type": "text", "text": header_text}
    if footer_text:
        interactive["footer"] = {"text": footer_text}

    wamid = None
    data = None
    try:
        url = f"{config.META_BASE_URL}/{WAPP_NUMBER_ID}/messages"
        data = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": msisdn,
            "type": "interactive",
            "interactive": interactive,
        }
        HEADERS = {
            "Authorization": f"Bearer {META_API_KEY}",
            "Content-Type": "application/json",
        }
        response = meta_http.post(url, headers=HEADERS, json=data)
        response.raise_for_status()
        response_json = response.json()
        if response_json.get("messages"):
            wamid = response_json["messages"][0].get("id")
            data["id"] = wamid
    except Exception as e:
        log.error(
            "send_flow_error",
            error=str(e),
            phone=msisdn,
            flow_id=flow_id,
            flow_token=flow_token,
            response=getattr(getattr(e, "response", None), "text", ""),
        )
        return None
    finally:
        if data:
            MessageWpp(data, msisdn, channel, wamid=wamid, status="sent")
    return wamid


def send_video(channel, msisdn, media_id, caption="", public_url=None):
    """Envia um video ja carregado (media id) na janela de 24h ABERTA.

    Sem template e sem custo de conversa — e o caminho preferido quando o
    produtor respondeu nas ultimas 24h. Fora da janela, o video tem de ir como
    header do template (send_template + header_video_id).

    `public_url` nao vai para a Meta: e gravada em messages_wpp como
    `media_public_url` para o chat de atendimento conseguir TOCAR o video. Sem
    ela o front so tem o media_id, que exige token, e mostra "Video
    indisponivel" — mesmo padrao ja usado para imagem recebida.
    """
    channel = _resolve_channel(channel)
    META_API_KEY = config.APIS_AVAILABLE.get(channel, "")
    wamid = None
    data = None
    try:
        url = f"{config.META_BASE_URL}/{channel}/messages"
        video = {"id": media_id}
        if caption:
            video["caption"] = caption
        data = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": msisdn,
            "type": "video",
            "video": video,
        }
        if public_url:
            # Fora do payload da Meta, dentro do content que gravamos.
            data["media_public_url"] = public_url
        response = meta_http.post(
            url,
            headers={"Authorization": f"Bearer {META_API_KEY}",
                     "Content-Type": "application/json"},
            json=data,
        )
        response.raise_for_status()
        rj = response.json()
        if rj.get("messages"):
            wamid = rj["messages"][0].get("id")
            data["id"] = wamid
    except Exception as e:
        log.error(f"send_video falhou para {msisdn}: {e}")
    finally:
        if data:
            MessageWpp(data, msisdn, channel, wamid=wamid, status="sent")
    return wamid


def upload_media(channel, caminho, mime_type="video/mp4"):
    """Sobe um arquivo LOCAL para a Meta e devolve o media id.

    Existe para o video de alarme: o arquivo e produzido pelo backend_plates e
    fica no volume compartilhado (/home/ubuntu), entao quem tem o token da Meta
    le do disco e sobe — sem URL publica no meio, que exporia dados da granja a
    quem tivesse o link.

    O media id e POR NUMERO (o upload vai no phone_number_id) e a Meta o mantem
    por 30 dias. Devolve None quando falha; o chamador decide se envia sem
    video ou desiste.
    """
    import os

    channel = _resolve_channel(channel)
    META_API_KEY = config.APIS_AVAILABLE.get(channel, "")
    if not os.path.exists(caminho):
        log.error(f"upload_media: arquivo inexistente {caminho}")
        return None
    try:
        url = f"{config.META_BASE_URL}/{channel}/media"
        with open(caminho, "rb") as f:
            response = meta_http.post_idempotente(
                url,
                headers={"Authorization": f"Bearer {META_API_KEY}"},
                data={"messaging_product": "whatsapp", "type": mime_type},
                files={"file": (os.path.basename(caminho), f, mime_type)},
                timeout=(meta_http.TIMEOUT_S, 300),
            )
        response.raise_for_status()
        media_id = response.json().get("id")
        log.info(f"upload_media: {caminho} -> {media_id} (canal {channel})")
        return media_id
    except Exception as e:
        log.error(f"upload_media falhou para {caminho}: {e}")
        return None


def send_template(channel, msisdn, template_id, values, messageid=None, header_image=None, header_video_id=None):
    channel = _resolve_channel(channel)
    WAPP_NUMBER_ID = channel
    META_API_KEY = config.APIS_AVAILABLE.get(channel, "")
    log.info(f"Sending template message to {msisdn}: {values}")
    values_payload = []
    for value in values:
        values_payload.append({"type": "text", "text": value})

    wamid = None
    data = None
    try:
        url = f"{config.META_BASE_URL}/{WAPP_NUMBER_ID}/messages"
        data = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": msisdn,
            "type": "template",
            "template": {
                "name": template_id,
                "language": {"code": "pt_BR"},
                "components": _template_components(values_payload, header_image, header_video_id),
            },
        }
        HEADERS = {
            "Authorization": f"Bearer {META_API_KEY}",
            "Content-Type": "application/json",
        }
        response = meta_http.post(url, headers=HEADERS, json=data)
        response.raise_for_status()
        response_json = response.json()

        if "messages" in response_json and len(response_json["messages"]) > 0:
            wamid = response_json["messages"][0].get("id")
            data["id"] = wamid

            if messageid:
                TemplateMessageIdRel(messageid, wamid)

    except Exception as e:
        log.error(
            "send_template_error",
            error=str(e),
            phone=msisdn,
            response=getattr(getattr(e, "response", None), "text", ""),
        )

    finally:
        if data:
            MessageWpp(data, msisdn, channel, wamid=wamid, status="sent")
