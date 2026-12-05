import discord
import aiohttp
import asyncio
import json
import base64
import re
import os
import io
import contextvars
import traceback
from datetime import datetime, timezone, timedelta
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))

# ─── CONFIGURAÇÃO ───────────────────────────────────────────────
DISCORD_TOKEN    = os.environ.get("DISCORD_TOKEN")
CHANNEL_ID       = 1515076780845695057   # canal 1 (principal)
CHANNEL_ID_2     = 1575351888063369356   # canal 2 (ranking independente)
ANTHROPIC_KEY    = os.environ.get("ANTHROPIC_API_KEY")
SHEETS_JSON_FILE = os.path.join(BASE_DIR, "rise-bot-cp2.json")
SPREADSHEET_ID   = "1-JrUd_siOexwq-p92X3DCHMogPYOlu7Da6i8WSvOt6g"
MEMBERS_SHEET    = "MEMBERS"
RANKING_SHEET    = "Ranking"
RANKING_SHEET_2  = os.environ.get("RANKING_SHEET_2", "Ranking2")
DATA_DIR         = os.environ.get("DATA_DIR", BASE_DIR)  # no Railway: apontar para o Volume (ex: /data)
STATE_FILE       = os.path.join(DATA_DIR, "ranking_state.json")
STATE_FILE_2     = os.path.join(DATA_DIR, "ranking_state_2.json")
ADMIN_ROLE_NAME  = "Admin"
BRASILIA_TZ      = timezone(timedelta(hours=-3))
# ────────────────────────────────────────────────────────────────

# Cada canal tem seu proprio estado (pontos) e sua propria aba de ranking. Todos usam a mesma aba MEMBERS.
CHANNELS = {
    CHANNEL_ID:   {"state_file": STATE_FILE,   "ranking_sheet": RANKING_SHEET,   "principal": True},
    CHANNEL_ID_2: {"state_file": STATE_FILE_2, "ranking_sheet": RANKING_SHEET_2, "principal": False},
}
_ctx = contextvars.ContextVar("canal_ctx", default=CHANNELS[CHANNEL_ID])

intents = discord.Intents.all()
client  = discord.Client(intents=intents)

# ── Estado persistente ───────────────────────────────────────────

def load_state():
    state_file = _ctx.get()["state_file"]
    if Path(state_file).exists():
        with open(state_file, "r", encoding="utf-8") as f:
            return json.load(f)
    # Primeira execucao no Railway: importa o estado do PC se a variavel INITIAL_STATE_JSON existir
    initial = os.environ.get("INITIAL_STATE_JSON") if _ctx.get()["principal"] else None
    if initial:
        try:
            state = json.loads(initial)
            save_state(state)
            return state
        except json.JSONDecodeError:
            print("[AVISO] INITIAL_STATE_JSON invalido, iniciando com estado vazio.")
    return {
        "player_points": {},        # {"PirataDM": 8, ...} — acumula pra sempre
        "processed_messages": [],
        "last_message_id": None,
        "excluded_players": []      # nomes (normalizados) removidos manualmente do ranking
    }

def save_state(state):
    state_file = _ctx.get()["state_file"]
    os.makedirs(os.path.dirname(state_file), exist_ok=True)
    with open(state_file, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)

# ── Google Sheets Auth ───────────────────────────────────────────

async def get_sheets_token() -> str:
    """Gera token de acesso OAuth2 usando Service Account."""
    import time
    creds_env = os.environ.get("GOOGLE_CREDENTIALS_JSON")
    if creds_env:
        creds = json.loads(creds_env)
    else:
        with open(SHEETS_JSON_FILE, "r") as f:
            creds = json.load(f)

    now = int(time.time())
    payload = {
        "iss": creds["client_email"],
        "scope": "https://www.googleapis.com/auth/spreadsheets",
        "aud": "https://oauth2.googleapis.com/token",
        "iat": now,
        "exp": now + 3600
    }

    import base64 as b64
    from cryptography.hazmat.primitives import serialization, hashes
    from cryptography.hazmat.primitives.asymmetric import padding
    from cryptography.hazmat.backends import default_backend

    header  = b64.urlsafe_b64encode(json.dumps({"alg": "RS256", "typ": "JWT"}).encode()).rstrip(b"=")
    body    = b64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=")
    message = header + b"." + body

    private_key = serialization.load_pem_private_key(
        creds["private_key"].encode(), password=None, backend=default_backend()
    )
    signature = private_key.sign(message, padding.PKCS1v15(), hashes.SHA256())
    sig_b64   = b64.urlsafe_b64encode(signature).rstrip(b"=")
    jwt_token = (message + b"." + sig_b64).decode()

    async with aiohttp.ClientSession() as session:
        async with session.post(
            "https://oauth2.googleapis.com/token",
            data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": jwt_token}
        ) as resp:
            result = await resp.json()
            return result["access_token"]

async def sheets_get(token: str, range_: str) -> list:
    url = f"https://sheets.googleapis.com/v4/spreadsheets/{SPREADSHEET_ID}/values/{range_}"
    async with aiohttp.ClientSession() as session:
        async with session.get(url, headers={"Authorization": f"Bearer {token}"}) as resp:
            result = await resp.json()
            return result.get("values", [])

async def sheets_update(token: str, range_: str, values: list):
    url = f"https://sheets.googleapis.com/v4/spreadsheets/{SPREADSHEET_ID}/values/{range_}?valueInputOption=RAW"
    async with aiohttp.ClientSession() as session:
        async with session.put(
            url,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json={"range": range_, "majorDimension": "ROWS", "values": values}
        ) as resp:
            return await resp.json()

# ── Carregar membros da planilha ────────────────────────────────

MEMBER_CP = {}  # {nome_normalizado: CP} preenchido por load_members (coluna B da aba MEMBERS)

async def load_members() -> dict:
    """Retorna {nome_normalizado: nome_oficial} lendo a aba MEMBERS (coluna A = Nome, coluna B = CP)."""
    token  = await get_sheets_token()
    values = await sheets_get(token, f"'{MEMBERS_SHEET}'!A2:B1000")
    members = {}
    cps = {}
    for row in values:
        if not row or not row[0].strip():
            continue
        name = row[0].strip()
        members[normalize(name)] = name
        cps[normalize(name)] = row[1].strip() if len(row) > 1 and row[1].strip() else "Sem CP"
    MEMBER_CP.clear()
    MEMBER_CP.update(cps)
    return members

def normalize(name: str) -> str:
    """Normaliza nome para comparação insensível a case e ambiguidades l/I/1."""
    n = name.lower().strip()
    n = n.replace("1", "l").replace("i", "l")
    return n

def parse_cmd_name_qty(content: str, prefix: str):
    """Extrai nome e quantidade de um comando como '!addpontos PirataDM 5'."""
    rest = content.strip()[len(prefix):].strip()
    if not rest:
        return None, None
    parts = rest.rsplit(maxsplit=1)
    if len(parts) != 2:
        return None, None
    name, qty_str = parts
    try:
        return name.strip(), int(qty_str)
    except ValueError:
        return None, None

def is_weekend_window(dt: datetime) -> bool:
    """Sexta 18h00 ate segunda 05h59, horario de Brasilia (2 pontos por presenca)."""
    weekday = dt.weekday()  # Segunda=0 ... Domingo=6
    if weekday == 4:
        return dt.hour >= 18
    if weekday in (5, 6):
        return True
    if weekday == 0:
        return dt.hour < 6
    return False

def credit_points(state: dict, name: str, qtd: int):
    """Soma pontos reaproveitando a chave já existente (case-insensitive), evitando duplicar o mesmo jogador com grafias diferentes."""
    norm = normalize(name)
    existing = next((k for k in state["player_points"] if normalize(k) == norm), None)
    if existing:
        state["player_points"][existing] += qtd
        return existing, state["player_points"][existing]
    state["player_points"][name] = qtd
    return name, qtd

# ── Extrair nomes via Claude Vision ─────────────────────────────

ANTHROPIC_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-5-5")

def safe_media_type(content_type, image_bytes: bytes = b"") -> str:
    """Descobre o tipo real da imagem pelos primeiros bytes do arquivo (o Discord pode informar um tipo diferente do real).
    So se os bytes nao forem reconhecidos usa o tipo informado. A API aceita png, jpeg, gif e webp."""
    head = image_bytes[:12]
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"GIF87a") or head.startswith(b"GIF89a"):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    ct = (content_type or "").split(";")[0].strip().lower()
    if ct == "image/jpg":
        ct = "image/jpeg"
    return ct if ct in ("image/png", "image/jpeg", "image/gif", "image/webp") else "image/png"

def preparar_imagem(image_bytes: bytes):
    """Reduz imagens grandes demais (acima de ~4,5 MB ou lado maior que 7000 px). Retorna (bytes, media_type) ou None se nao precisar."""
    try:
        from PIL import Image
    except Exception:
        return None
    try:
        img = Image.open(io.BytesIO(image_bytes))
        w, h = img.size
        if len(image_bytes) <= 4_500_000 and max(w, h) <= 7000:
            return None
        img = img.convert("RGB")
        lado = 3000
        while lado >= 1000:
            c = img.copy()
            c.thumbnail((lado, lado))
            for q in (90, 80, 70):
                buf = io.BytesIO()
                c.save(buf, "JPEG", quality=q)
                if buf.tell() <= 4_500_000:
                    return buf.getvalue(), "image/jpeg"
            lado -= 500
    except Exception as e:
        print(f"[AVISO] nao foi possivel reduzir a imagem: {e}")
    return None

async def extract_names_from_image(image_bytes: bytes, members: dict, media_type: str = "image/png") -> list:
    image_b64 = base64.b64encode(image_bytes).decode("utf-8")
    roster = list(members.values())

    payload = {
        "model": ANTHROPIC_MODEL,
        "max_tokens": 4000,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": image_b64}},
                {"type": "text", "text": (
                    "CRITICAL: Your entire response must be ONLY a raw JSON object, no explanations, no markdown, "
                    "no text before or after. Format: {\"server_time\": \"HH:MM\", \"names\": [\"Name1\", \"Name2\"]}.\n"
                    "server_time is the time shown after 'Server Time:' in the screenshot (24h, HH:MM). "
                    "Use null if it is not visible.\n\n"
                    "This is a Lineage 2 screenshot. Extract player character names ONLY from the party. "
                    "There are two possible layouts, handle both:\n"
                    "(1) The 'Party Members' window: take every name in the list plus the name in the Leader field above it.\n"
                    "(2) The compact party window (a narrow vertical list where each member has HP/MP bars, the leader has a crown icon): "
                    "take EVERY name in that list, including the leader with the crown, AND the player's own character shown "
                    "at the bottom of the list with its level badge and CP/HP/MP bars. That bottom name is a party member too, "
                    "do not skip it.\n"
                    "Do NOT extract names from chat, the game world, clan titles, or system messages.\n\n"
                    "Official member roster (use for OCR correction of ambiguous characters l/I/1/L):\n"
                    f"{json.dumps(roster)}\n\n"
                    "If a name you read closely matches one in the roster (ignoring case and l/I/1/L swaps), "
                    "return it EXACTLY as it appears in the roster.\n\n"
                    "REMEMBER: respond with ONLY the JSON object. "
                    'Example: {"server_time": "19:47", "names": ["PirataDM", "HanzelL"]}'
                )}
            ]
        }]
    }

    headers = {
        "x-api-key": ANTHROPIC_KEY,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json"
    }

    result = None
    async with aiohttp.ClientSession() as session:
        for tentativa in range(4):
            async with session.post("https://api.anthropic.com/v1/messages", json=payload, headers=headers) as resp:
                result = await resp.json()
                if resp.status == 200:
                    break
                if resp.status in (429, 500, 502, 503, 504, 529) and tentativa < 3:
                    await asyncio.sleep(5 * (tentativa + 1))
                    continue
                raise Exception(f"API erro {resp.status}: {result.get('error', {}).get('message', str(result))}")
    blocos = result.get("content") or []
    text = "".join(b.get("text", "") for b in blocos if isinstance(b, dict) and b.get("type") == "text")
    if not text.strip():
        print(f"[DEBUG] resposta sem texto. stop_reason={result.get('stop_reason')} tipos={[b.get('type') for b in blocos if isinstance(b, dict)]} bruto={str(result)[:600]}")
        raise RuntimeError("resposta inválida: a leitura da imagem voltou sem texto")
    text = text.strip().replace("```json", "").replace("```", "").strip()
    data = None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        m_obj = re.search(r'\{[\s\S]*\}', text)
        m_arr = re.search(r'\[[\s\S]*?\]', text)
        try:
            if m_obj:
                data = json.loads(m_obj.group(0))
            elif m_arr:
                data = json.loads(m_arr.group(0))
        except json.JSONDecodeError:
            data = None
        if data is None:
            raise Exception(f"Resposta inválida: {text[:200]}")
    hora = None
    if isinstance(data, dict):
        names = data.get("names")
        hora = data.get("server_time")
    else:
        names = data
    if not isinstance(names, list):
        names = []  # imagem sem painel de party, nenhum nome a extrair
    hh = None
    if isinstance(hora, str):
        m = re.match(r"\s*(\d{1,2})\s*:\s*(\d{2})", hora)
        if m and 0 <= int(m.group(1)) <= 23:
            hh = int(m.group(1))
    return [n.strip() for n in names if isinstance(n, str) and n.strip()], hh

# ── Atualizar Google Sheets ──────────────────────────────────────

async def ensure_sheet_tab(token: str, nome_aba: str):
    """Cria a aba de ranking se ela ainda nao existir na planilha."""
    base = f"https://sheets.googleapis.com/v4/spreadsheets/{SPREADSHEET_ID}"
    headers = {"Authorization": f"Bearer {token}"}
    async with aiohttp.ClientSession() as session:
        async with session.get(f"{base}?fields=sheets.properties.title", headers=headers) as resp:
            info = await resp.json()
        titulos = [sh["properties"]["title"] for sh in info.get("sheets", [])]
        if nome_aba not in titulos:
            async with session.post(f"{base}:batchUpdate", headers=headers,
                                    json={"requests": [{"addSheet": {"properties": {"title": nome_aba}}}]}) as resp:
                res = await resp.json()
                print(f"[INFO] aba '{nome_aba}' criada: {resp.status}")
                if resp.status != 200:
                    raise RuntimeError(f"nao foi possivel criar a aba {nome_aba}: {res}")

async def update_sheets(state: dict, members: dict):
    token = await get_sheets_token()
    ranking_sheet = _ctx.get()["ranking_sheet"]
    await ensure_sheet_tab(token, ranking_sheet)
    excluded = set(state.get("excluded_players", []))
    raw_pts = {name: pts for name, pts in state.get("player_points", {}).items() if normalize(name) not in excluded}

    # Rede de segurança: mescla qualquer duplicata remanescente (mesmo nome com grafia diferente),
    # somando os pontos e preferindo a grafia oficial cadastrada na aba MEMBERS.
    player_pts = {}
    for name, pts in raw_pts.items():
        norm = normalize(name)
        canonical = members.get(norm, name)  # usa a grafia oficial da planilha MEMBERS, se existir
        existing_key = next((k for k in player_pts if normalize(k) == norm), None)
        if existing_key:
            player_pts[existing_key] += pts
        else:
            player_pts[canonical] = pts

    # Jogadores com 0 pontos (ou menos) não aparecem na planilha
    player_pts = {name: pts for name, pts in player_pts.items() if pts > 0}

    rows = [["Nome", "Pontos"]]
    for name, pts in sorted(player_pts.items(), key=lambda x: (-x[1], x[0])):
        rows.append([name, pts])

    clear_url = f"https://sheets.googleapis.com/v4/spreadsheets/{SPREADSHEET_ID}/values/'{ranking_sheet}'!A1:B1000:clear"
    async with aiohttp.ClientSession() as session:
        await session.post(clear_url, headers={"Authorization": f"Bearer {token}"})

    await sheets_update(token, f"'{ranking_sheet}'!A1:B{len(rows)}", rows)

    # Também mescla o estado local, pra parar de arrastar a duplicata pra sempre
    state["player_points"] = player_pts


# ── Processar mensagens novas ────────────────────────────────────

def erro_publico(e: Exception) -> str:
    """Mensagem de erro segura para exibir no Discord. O texto tecnico completo fica apenas nos logs."""
    t = str(e).lower()
    if "credit balance" in t or "billing" in t:
        return "o serviço de leitura de imagens está sem saldo. Avise o administrador do bot."
    if "api erro 401" in t or "api erro 403" in t or "authentication" in t or "permission" in t:
        return "a chave do serviço de leitura de imagens é inválida ou sem permissão. Avise o administrador do bot."
    if "api erro 429" in t or "rate" in t:
        return "o limite de uso do serviço de leitura de imagens foi atingido. Tente de novo em alguns minutos."
    if "api erro 5" in t or "overloaded" in t:
        return "o serviço de leitura de imagens está indisponível no momento. Tente de novo em alguns minutos."
    if "resposta inválida" in t:
        return "a leitura da imagem não retornou nomes em formato válido."
    if "image exceeds" in t or "too large" in t or "5 mb" in t or "dimensions" in t or "image size" in t:
        return "a imagem é grande demais para ser lida. Envie um print menor."
    if "download da imagem" in t:
        return "não foi possível baixar a imagem do Discord. Tente de novo."
    if isinstance(e, asyncio.TimeoutError) or "timeout" in t or "timed out" in t:
        return "a leitura demorou demais. Tente de novo."
    return f"falha ao ler a imagem (código {type(e).__name__}, detalhes nos logs do bot)."

async def process_new_messages(channel, state: dict, members: dict, ignorar_cursor: bool = False, forcar_bonus: bool = False) -> list:
    """Processa imagens novas e retorna lista de eventos processados."""
    after_id = None if ignorar_cursor else state.get("last_message_id")
    kwargs = {"limit": None, "oldest_first": True}
    if after_id:
        kwargs["after"] = discord.Object(id=int(after_id))

    events = []
    ultimo_id = after_id
    cursor_travado = False

    async for msg in channel.history(**kwargs):
        if msg.author.bot:
            if not cursor_travado:
                ultimo_id = str(msg.id)
            continue

        msg_id = str(msg.id)
        images = [a for a in msg.attachments if a.content_type and "image" in a.content_type]
        if not images or msg_id in state["processed_messages"]:
            if not cursor_travado:
                ultimo_id = msg_id
            continue

        msg_dt = msg.created_at.replace(tzinfo=timezone.utc).astimezone(BRASILIA_TZ)
        pts_por_presenca = 2 if (forcar_bonus or is_weekend_window(msg_dt)) else 1

        event_names_ignorados = []
        event_erros = []
        leituras = []  # (hora_do_jogo, [nomes]) de cada imagem; so aplicadas se todas forem lidas sem erro

        for attachment in images:
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.get(attachment.url) as resp:
                        image_bytes = await resp.read()
                if resp.status != 200 or not image_bytes:
                    raise RuntimeError(f"download da imagem falhou (HTTP {resp.status}, {len(image_bytes)} bytes)")
                mt = safe_media_type(attachment.content_type, image_bytes)
                prep = preparar_imagem(image_bytes)
                if prep:
                    print(f"[INFO] {attachment.filename}: imagem reduzida de {len(image_bytes)} bytes")
                    image_bytes, mt = prep
                names, hora = await extract_names_from_image(image_bytes, members, mt)
                leituras.append((hora, names))
            except Exception as e:
                print(f"[ERRO] {attachment.filename}: {type(e).__name__}: {e}")
                traceback.print_exc()
                event_erros.append(f"{attachment.filename}: {erro_publico(e)}")

        if event_erros:
            # Falhou: nao credita nada, nao marca como processada e trava o cursor para tentar de novo no proximo !atualizar
            cursor_travado = True
            events.append({
                "msg_id": msg_id,
                "date": msg_dt.strftime("%Y-%m-%d %H:%M"),
                "is_weekend": pts_por_presenca == 2,
                "pontos_por_presenca": pts_por_presenca,
                "bonus_forcado": forcar_bonus,
                "validos": [],
                "ignorados": event_names_ignorados,
                "erros": event_erros
            })
            continue

        # Separa as imagens em eventos pela hora do jogo (Server Time) mostrada nos prints.
        # Prints sem hora legivel entram no mesmo evento da imagem anterior (ou da primeira com hora).
        horas = [h for h, _ in leituras if h is not None]
        grupos = {}  # hora -> lista de nomes (mantem ordem de aparicao)
        ultima_hora = horas[0] if horas else None
        for hora, names in leituras:
            if hora is None:
                hora = ultima_hora
            else:
                ultima_hora = hora
            grupos.setdefault(hora, []).extend(names)

        excluded = set(state.get("excluded_players", []))
        base_date = msg_dt.strftime("%Y-%m-%d %H:%M")
        for hora, names in grupos.items():
            validos = []
            ja_pontuados_no_evento = set()  # evita contar 2x o mesmo jogador no mesmo evento
            ignorados = []
            for name in names:
                norm = normalize(name)
                if norm not in members or norm in excluded:
                    ignorados.append(name)
                    continue
                if norm in ja_pontuados_no_evento:
                    continue
                official = members[norm]
                validos.append(official)
                ja_pontuados_no_evento.add(norm)
                credit_points(state, official, pts_por_presenca)
            ignorados = list(dict.fromkeys(ignorados))
            label = base_date if len(grupos) == 1 or hora is None else f"{base_date} (jogo {hora:02d}h)"
            events.append({
                "msg_id": msg_id,
                "date": label,
                "is_weekend": pts_por_presenca == 2,
                "pontos_por_presenca": pts_por_presenca,
                "bonus_forcado": forcar_bonus,
                "validos": validos,
                "ignorados": ignorados,
                "erros": []
            })

        state["processed_messages"].append(msg_id)
        if not cursor_travado:
            ultimo_id = msg_id

    if ultimo_id:
        state["last_message_id"] = ultimo_id

    return events

# ── Formatar resumo do !atualizar ────────────────────────────────

def format_update_summary(events: list, state: dict) -> str:
    if not events:
        return "✅ Nenhum evento novo encontrado."

    falhas = sum(1 for e in events if e.get("erros"))
    lines = []
    if any(e.get("bonus_forcado") for e in events):
        lines.append("⚠️ Bônus de fim de semana forçado (2 pontos em todos os eventos)")
    lines.append(f"📊 **{len(events)} evento(s) encontrado(s)**" + (f", **{falhas} com falha**" if falhas else "") + "\n")
    for i, ev in enumerate(events, 1):
        if ev.get("bonus_forcado"):
            weekend_str = " 🌟 **FIM DE SEMANA (x2)**"
        elif ev["is_weekend"]:
            weekend_str = f" 🌟 **{ev['pontos_por_presenca']} pts/presença**"
        else:
            weekend_str = f" ({ev['pontos_por_presenca']} pt/presença)"
        lines.append(f"**Evento {i}** — {ev['date']}{weekend_str}")
        if ev["validos"]:
            por_cp = {}  # CP -> jogadores (ordem de aparicao)
            for nome in ev["validos"]:
                por_cp.setdefault(MEMBER_CP.get(normalize(nome), "Sem CP"), []).append(nome)
            ppp = ev["pontos_por_presenca"]
            for cp, nomes in por_cp.items():
                lines.append(f"  • **{cp}**: {len(nomes)}×{ppp} presença = **{len(nomes) * ppp} pts**")
                lines.append(f"    Jogadores: {', '.join(nomes)}")
            lines.append(f"  ✅ Total: {len(ev['validos'])} jogadores, **{len(ev['validos']) * ppp} pts**")
        if ev["ignorados"]:
            lines.append(f"  ⚠️ Não cadastrados (ignorados): {', '.join(ev['ignorados'])}")
        agrupados = {}
        for erro in ev.get("erros", []):
            motivo = erro.split(": ", 1)[1] if ": " in erro else erro
            agrupados[motivo] = agrupados.get(motivo, 0) + 1
        for motivo, qtd in agrupados.items():
            lines.append(f"  ❌ {qtd} imagem(ns) com falha, nenhum ponto creditado: {motivo[:250]}")
        if ev.get("erros"):
            lines.append("  🔁 Rode !atualizar de novo para tentar outra vez.")
        lines.append("")

    lines.append("```")
    lines.append("🏆 RANKING")
    lines.append("─" * 30)
    sorted_players = sorted(state["player_points"].items(), key=lambda x: -x[1])
    for i, (name, pts) in enumerate(sorted_players[:30], 1):
        lines.append(f"{i:>2}. {name:<20} {pts:>4} pts")
    lines.append("─" * 30)
    lines.append("```")
    lines.append("✅ Google Sheets atualizado!")

    return "\n".join(lines)

# ── Eventos Discord ──────────────────────────────────────────────

def is_admin(message: discord.Message) -> bool:
    return any(role.name == ADMIN_ROLE_NAME for role in message.author.roles)

async def send_long_message(channel, text: str, limite: int = 1900):
    """Envia texto longo em varias mensagens (limite de 2000 do Discord). Se um bloco de codigo (```) ficar aberto
    no fim de uma parte, fecha nela e reabre na proxima, para nao quebrar a formatacao."""
    if len(text) <= limite:
        await channel.send(text)
        return

    reserva = 8  # espaco para fechar/reabrir o bloco
    max_linha = limite - reserva
    partes, bloco = [], ""
    for linha in text.split("\n"):
        while len(linha) > max_linha:
            if bloco:
                partes.append(bloco)
                bloco = ""
            partes.append(linha[:max_linha])
            linha = linha[max_linha:]
        if len(bloco) + len(linha) + 1 > max_linha:
            partes.append(bloco)
            bloco = linha
        else:
            bloco = f"{bloco}\n{linha}" if bloco else linha
    if bloco:
        partes.append(bloco)

    aberto = False
    for parte in partes:
        if aberto:
            parte = "```\n" + parte
        aberto = parte.count("```") % 2 == 1
        if aberto:
            parte = parte + "\n```"
        await channel.send(parte)

@client.event
async def on_message(message: discord.Message):
    if message.channel.id not in CHANNELS:
        return
    if message.author.bot:
        return
    _ctx.set(CHANNELS[message.channel.id])

    cmd = message.content.strip().lower()
    admin_commands = ("!atualizar", "!atualizar fds", "!bonus", "!forcar", "!resetpontos")
    admin_prefixes = ("!bonus ", "!addpontos ", "!addbonus ", "!removepontos ", "!removeplayer ", "!addplayer ", "!reprocessar ")

    if cmd in admin_commands or cmd.startswith(admin_prefixes):
        if not is_admin(message):
            await message.channel.send(f"⛔ Apenas membros com o cargo **{ADMIN_ROLE_NAME}** podem usar este comando.")
            return

    # !atualizar — processa imagens novas e atualiza Sheets
    if cmd == "!atualizar":
        await message.channel.send("⏳ Processando eventos novos...")
        try:
            members = await load_members()
            if not members:
                await message.channel.send("❌ Não foi possível carregar a aba MEMBERS. Verifique o compartilhamento da planilha.")
                return

            state = load_state()
            events = await process_new_messages(message.channel, state, members)
            await update_sheets(state, members)
            save_state(state)

            summary = format_update_summary(events, state)
            await send_long_message(message.channel, summary)
        except Exception as e:
            await message.channel.send(f"❌ Erro durante atualização: {e}")
        return

    # !forcar — revarre todo o canal sem resetar dados, só pula duplicados
    if cmd == "!forcar":
        await message.channel.send("⏳ Revarrendo todo o canal sem resetar dados...")
        try:
            members = await load_members()
            if not members:
                await message.channel.send("❌ Não foi possível carregar a aba MEMBERS.")
                return
            state = load_state()
            events = await process_new_messages(message.channel, state, members, ignorar_cursor=True)
            await update_sheets(state, members)
            save_state(state)
            summary = format_update_summary(events, state)
            await send_long_message(message.channel, summary)
        except Exception as e:
            await message.channel.send(f"❌ Erro: {e}")
        return

    # !ranking — mostra ranking atual sem processar nada (qualquer um pode usar)
    if cmd == "!ranking":
        state = load_state()
        player_pts = {name: pts for name, pts in state.get("player_points", {}).items() if pts > 0}
        if not player_pts:
            await message.channel.send("Nenhuma pontuação registrada ainda.")
            return
        lines = ["```", "🏆 RANKING", "─" * 30]
        for i, (name, pts) in enumerate(sorted(player_pts.items(), key=lambda x: -x[1])[:30], 1):
            lines.append(f"{i:>2}. {name:<20} {pts:>4} pts")
        lines.append("─" * 30)
        lines.append("```")
        await send_long_message(message.channel, "\n".join(lines))
        return

    # !addpontos NomeDoJogador quantidade — adiciona pontos manualmente (admin)
    if cmd.startswith("!addpontos "):
        name, qtd = parse_cmd_name_qty(message.content, "!addpontos")
        if name is None:
            await message.channel.send("❌ Uso correto: `!addpontos NomeDoJogador quantidade`")
            return
        state = load_state()
        norm = normalize(name)
        state["excluded_players"] = [n for n in state.get("excluded_players", []) if n != norm]
        existing = next((k for k in state["player_points"] if normalize(k) == norm), None)
        if existing:
            state["player_points"][existing] += qtd
            novo_total = state["player_points"][existing]
        else:
            state["player_points"][name] = qtd
            novo_total = qtd
        members = await load_members()
        await update_sheets(state, members)
        save_state(state)
        await message.channel.send(f"✅ **+{qtd} pts** para **{name}** (novo total: **{novo_total} pts**) — Sheets atualizado!")
        return

    # !addbonus NomeDoJogador presencas — adiciona presencas com bonus de fim de semana (2 pts cada) (admin)
    if cmd.startswith("!addbonus "):
        name, presencas = parse_cmd_name_qty(message.content, "!addbonus")
        if name is None:
            await message.channel.send("❌ Uso correto: `!addbonus NomeDoJogador presenças` (cada presença vale 2 pts, bônus de fim de semana)")
            return
        qtd = presencas * 2
        state = load_state()
        norm = normalize(name)
        state["excluded_players"] = [n for n in state.get("excluded_players", []) if n != norm]
        existing = next((k for k in state["player_points"] if normalize(k) == norm), None)
        if existing:
            state["player_points"][existing] += qtd
            novo_total = state["player_points"][existing]
        else:
            state["player_points"][name] = qtd
            novo_total = qtd
        members = await load_members()
        await update_sheets(state, members)
        save_state(state)
        await message.channel.send(f"✅ **+{qtd} pts** ({presencas} presença(s) × 2, bônus de fim de semana) para **{name}** (novo total: **{novo_total} pts**) — Sheets atualizado!")
        return

    # !removepontos NomeDoJogador quantidade — remove pontos manualmente (admin)
    if cmd.startswith("!removepontos "):
        name, qtd = parse_cmd_name_qty(message.content, "!removepontos")
        if name is None:
            await message.channel.send("❌ Uso correto: `!removepontos NomeDoJogador quantidade`")
            return
        state = load_state()
        norm = normalize(name)
        existing = next((k for k in state["player_points"] if normalize(k) == norm), None)
        if not existing:
            await message.channel.send(f"❌ Jogador **{name}** não encontrado no ranking.")
            return
        state["player_points"][existing] -= qtd
        novo_total = state["player_points"][existing]
        members = await load_members()
        await update_sheets(state, members)
        save_state(state)
        await message.channel.send(f"✅ **-{qtd} pts** de **{existing}** (novo total: **{novo_total} pts**) — Sheets atualizado!")
        return

    # !removeplayer NomeDoJogador — remove um jogador completamente do ranking (admin)
    if cmd.startswith("!removeplayer "):
        name = message.content.strip()[len("!removeplayer "):].strip()
        if not name:
            await message.channel.send("❌ Uso correto: `!removeplayer NomeDoJogador`")
            return
        state = load_state()
        norm = normalize(name)
        if "excluded_players" not in state:
            state["excluded_players"] = []
        if norm not in state["excluded_players"]:
            state["excluded_players"].append(norm)
        # remove também o registro de pontos, se existir
        existing = next((k for k in state["player_points"] if normalize(k) == norm), None)
        if existing:
            del state["player_points"][existing]
        members = await load_members()
        await update_sheets(state, members)
        save_state(state)
        await message.channel.send(f"✅ **{name}** removido do ranking (não aparece mais na planilha e não pontuará em novos eventos até ser readicionado com `!addplayer`).")
        return

    # !addplayer NomeDoJogador — readiciona um jogador removido anteriormente (admin)
    if cmd.startswith("!addplayer "):
        name = message.content.strip()[len("!addplayer "):].strip()
        if not name:
            await message.channel.send("❌ Uso correto: `!addplayer NomeDoJogador`")
            return
        state = load_state()
        norm = normalize(name)
        state["excluded_players"] = [n for n in state.get("excluded_players", []) if n != norm]
        members = await load_members()
        await update_sheets(state, members)
        save_state(state)
        await message.channel.send(f"✅ **{name}** readicionado ao ranking (volta a pontuar normalmente e a aparecer na planilha).")
        return

    # !reprocessar N — libera os ultimos N eventos ja processados e le de novo (admin).
    # Usar somente para eventos que sairam sem pontos por falha. Se o evento ja pontuou, os pontos seriam somados duas vezes.
    if cmd.startswith("!reprocessar "):
        try:
            n = int(cmd.split()[1])
        except (IndexError, ValueError):
            await message.channel.send("❌ Uso correto: `!reprocessar quantidade` (ex: `!reprocessar 6`)")
            return
        if n < 1 or n > 50:
            await message.channel.send("❌ Informe uma quantidade entre 1 e 50.")
            return
        await message.channel.send(f"⏳ Reprocessando os últimos {n} evento(s)...")
        try:
            members = await load_members()
            state = load_state()
            state["processed_messages"] = state["processed_messages"][:-n]
            events = await process_new_messages(message.channel, state, members, ignorar_cursor=True)
            await update_sheets(state, members)
            save_state(state)
            await send_long_message(message.channel, format_update_summary(events, state))
        except Exception as e:
            await message.channel.send(f"❌ Erro: {e}")
        return

    # !bonus — le os prints novos com bonus de fim de semana (2 pts) ignorando o horario da postagem (admin)
    # !bonus N — relê os ultimos N eventos ja processados, agora com bonus (os pontos antigos deles ficam somados: remova antes)
    if cmd == "!atualizar fds":
        cmd = "!bonus"
    if cmd == "!bonus" or cmd.startswith("!bonus "):
        n = None
        if cmd != "!bonus":
            try:
                n = int(cmd.split()[1])
            except (IndexError, ValueError):
                await message.channel.send("❌ Uso correto: `!bonus` (prints novos) ou `!bonus quantidade` (ex: `!bonus 3`)")
                return
            if n < 1 or n > 50:
                await message.channel.send("❌ Informe uma quantidade entre 1 e 50.")
                return
        await message.channel.send("⏳ Lendo prints com bônus de fim de semana (2 pts/presença)..." if n is None
                                   else f"⏳ Relendo os últimos {n} evento(s) com bônus de fim de semana (2 pts/presença)...")
        try:
            members = await load_members()
            if not members:
                await message.channel.send("❌ Não foi possível carregar a aba MEMBERS.")
                return
            state = load_state()
            if n is not None:
                state["processed_messages"] = state["processed_messages"][:-n]
            events = await process_new_messages(message.channel, state, members, ignorar_cursor=(n is not None), forcar_bonus=True)
            await update_sheets(state, members)
            save_state(state)
            await send_long_message(message.channel, format_update_summary(events, state))
        except Exception as e:
            await message.channel.send(f"❌ Erro: {e}")
        return

    # !resetpontos — zera toda a pontuação (admin)
    if cmd == "!resetpontos":
        state = load_state()
        state["player_points"] = {}
        members = await load_members()
        await update_sheets(state, members)
        save_state(state)
        await message.channel.send("✅ Pontuação de todos os jogadores zerada — Sheets atualizado!")
        return

@client.event
async def on_ready():
    print(f"✅ Bot conectado como {client.user}")
    print(f"📡 Canais: {CHANNEL_ID} (aba {RANKING_SHEET}) e {CHANNEL_ID_2} (aba {RANKING_SHEET_2})")
    print(f"📊 Planilha: {SPREADSHEET_ID}")
    print(f"💡 Comandos: !atualizar | !atualizar fds | !bonus | !forcar | !ranking | !addpontos | !addbonus | !removepontos | !removeplayer | !addplayer | !reprocessar | !resetpontos")

if __name__ == "__main__":
    if not DISCORD_TOKEN:
        raise RuntimeError("Defina a variável de ambiente DISCORD_TOKEN (arquivo .env).")
    if not ANTHROPIC_KEY:
        raise RuntimeError("Defina a variável de ambiente ANTHROPIC_API_KEY (arquivo .env).")
    client.run(DISCORD_TOKEN)
