"""
Monitor SEFAZ (TecnoSpeed) - checagem automatica de status + alerta por e-mail
================================================================================

O que este script faz:
1. Consulta a API publica que alimenta o grafico do https://monitor.tecnospeed.com.br
2. Classifica a resposta em: normal / lento / muito_lento / timeout / erro
   usando os mesmos limites mostrados no grafico do site
   (Normal <=2s | Lento <=5s | Muito lento <30s | Timeout >=30s | Erro)
3. Envia e-mail SOMENTE quando o status for muito_lento, timeout ou erro.
   "lento" nunca dispara e-mail (pode acontecer varias vezes ao dia).
4. Evita spam: so avisa de novo quando o estado muda, ou depois de X minutos
   se o problema continuar (RENOTIFY_MINUTES no config.json).
5. Quando volta para "normal", o estado e' resetado (proxima ocorrencia avisa de novo).

Este script foi desenhado para rodar via Tarefa Agendada do Windows,
disparando a cada N minutos (ex: 5 em 5 min). Ele NAO tem loop interno -
cada execucao faz uma checagem e termina.
"""

import json
import logging
import mimetypes
import os
import smtplib
import sys
from datetime import datetime, timedelta, timezone
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

import requests

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
STATE_PATH = BASE_DIR / "state.json"
LOG_PATH = BASE_DIR / "sefaz_monitor.log"
SIGNATURE_IMAGE_PATH = BASE_DIR / "Assinatura_digital.png"

API_URL = "https://monitor.tecnospeed.com.br/monitores"
STATUS_PAGE_URL = "https://monitor.tecnospeed.com.br/"

# Fuso horario de Brasilia (BRT). Usamos offset fixo -03:00

BRT = timezone(timedelta(hours=-3))

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_PATH, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger("sefaz_monitor")


# ---------------------------------------------------------------------------
# Config / State
# ---------------------------------------------------------------------------
def load_config() -> dict:
    if not CONFIG_PATH.exists():
        log.error("Arquivo config.json nao encontrado em %s", CONFIG_PATH)
        sys.exit(1)
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def load_state() -> dict:
    if STATE_PATH.exists():
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            try:
                return json.load(f)
            except json.JSONDecodeError:
                return {}
    return {}


def save_state(state: dict) -> None:
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------------------
# Consulta a API do Monitor SEFAZ
# ---------------------------------------------------------------------------
def fetch_worker_status(worker_id: str) -> dict | None:
    """Consulta o endpoint publico do Monitor SEFAZ para um worker_id especifico.

    Retorna o dict com {id, id_worker, status, datahora, tempo, erro}
    ou None se a consulta falhar.
    """
    headers = {
        "Referer": STATUS_PAGE_URL,
        "X-Requested-With": "XMLHttpRequest",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json",
    }
    params = {"current": "true", "worker_id": worker_id}

    try:
        resp = requests.get(API_URL, headers=headers, params=params, timeout=15)
        resp.raise_for_status()
        data = resp.json()
    except requests.RequestException as exc:
        log.error("Falha ao consultar worker_id=%s: %s", worker_id, exc)
        return None
    except ValueError:
        log.error("Resposta nao-JSON para worker_id=%s", worker_id)
        return None

    if not data:
        log.warning("Resposta vazia para worker_id=%s", worker_id)
        return None

    return data[0]


# ---------------------------------------------------------------------------
# Classificacao (mesmos limites do grafico do site)
# ---------------------------------------------------------------------------
def classify(record: dict) -> str:
    erro = (record.get("erro") or "").strip()
    tempo = record.get("tempo")

    if erro:
        return "erro"
    if tempo is None:
        return "erro"
    if tempo >= 30000:
        return "timeout"
    if tempo >= 5000:
        return "muito_lento"
    if tempo > 2000:
        return "lento"
    return "normal"


# Titulo curto exibido no badge/assunto do e-mail. Escrito em linguagem
# direta, pensado para quem NAO e' tecnico entender de cara o que esta havendo.
STATUS_LABELS = {
    "muito_lento": "Sistema apresentando Lentidão",
    "timeout": "Sistema com Erro de Conexão ou Fora do Ar",
    "erro": "Sistema Sefaz Inoperante",
    "recuperado": "Sistema Normalizado",
}

# Paragrafo explicativo, com orientacao pratica de o que fazer em cada caso.
STATUS_DESCRIPTIONS = {
    "muito_lento": (
        "o Sefaz {uf} está respondendo, porém com lentidão acima do normal.\n "
        "A emissão de notas fiscais pode demorar mais do que o esperado. "
        "Fique de olho: se a lentidão piorar, o serviço pode ficar indisponível."
    ),
    "timeout": (
        "o Sefaz {uf} não está respondendo dentro do tempo esperado (timeout de conexão). "
        "No momento, há indícios de instabilidade na comunicação com o serviço. "
        "A autorização de notas fiscais poderá apresentar atrasos ou indisponibilidade temporária."
    ),
    "erro": (
        "o Sefaz {uf} encontra-se indisponível no momento. "
        "Durante esse período, a autorização de notas fiscais poderá não ser concluída "
        "até que o serviço seja restabelecido."
    ),
    "recuperado": (
        "o Sefaz {uf} voltou a responder normalmente.\n "
        "Os serviços de autorização de notas fiscais foram normalizados e seguem operando dentro do esperado."
    ),
}

# Cores de cada severidade: destaque / fundo do badge / texto do badge
STATUS_COLORS = {
    "muito_lento": {"accent": "#D97706", "badge_bg": "#FEF3C7", "badge_text": "#92400E"},
    "timeout": {"accent": "#EA580C", "badge_bg": "#FFEDD5", "badge_text": "#9A3412"},
    "erro": {"accent": "#DC2626", "badge_bg": "#FEE2E2", "badge_text": "#991B1B"},
    "recuperado": {"accent": "#16A34A", "badge_bg": "#DCFCE7", "badge_text": "#166534"},
}

# Categorias que representam uma falha ativa. "lento" e "normal" nunca
# disparam e-mail sozinhas -- "normal" so' dispara quando representa uma
# RECUPERACAO de uma falha anterior (ver process_monitor).
ALERT_CATEGORIES = {"muito_lento", "timeout", "erro"}


# ---------------------------------------------------------------------------
# Envio de e-mail
# ---------------------------------------------------------------------------
def _format_datetime(record: dict) -> str:
    dt_utc = datetime.strptime(record["datahora"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(
        tzinfo=timezone.utc
    )
    dt_brt = dt_utc.astimezone(BRT)
    return dt_brt.strftime("%d/%m/%Y %H:%M BRT")


def build_email(
    monitor_label: str,
    uf: str,
    doc_type: str,
    category: str,
    record: dict,
    signature_cid: str = "assinatura_ati",
) -> tuple[str, str, str]:
    """Monta o e-mail de alerta (ou recuperacao).

    Retorna (subject, html_body, plain_text_body).
    `category` pode ser "muito_lento", "timeout", "erro" ou "recuperado".
    """
    status_label = STATUS_LABELS.get(category, category)
    description = STATUS_DESCRIPTIONS.get(category, "").format(uf=uf)
    colors = STATUS_COLORS.get(category, STATUS_COLORS["erro"])

    dt_str = _format_datetime(record)
    tempo_s = f"{record['tempo'] / 1000:.1f}s" if record.get("tempo") is not None else "N/A"

    subject = f"[Monitor SEFAZ] {doc_type} {uf}: {status_label}"

    plain_body = f"""{doc_type}: Sefaz {uf} — {status_label}

De acordo com o Monitor Sefaz, {description}

Tempo de resposta observado: {tempo_s}
Atualizado em: {dt_str}

Afetado:
  Autorizadores de {doc_type} - {uf}

Abrir página de status: {STATUS_PAGE_URL}

Atenciosamente,
Suporte - A.T.I. Brasil
"""

    html_body = f"""\
<!DOCTYPE html>
<html lang="pt-BR">
<head><meta charset="utf-8"></head>
<body style="margin:0;padding:0;background-color:#eef1f5;font-family:Segoe UI,Arial,Helvetica,sans-serif;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background-color:#eef1f5;padding:32px 16px;">
  <tr>
    <td align="center">
      <table role="presentation" width="560" cellpadding="0" cellspacing="0" style="max-width:560px;width:100%;background-color:#ffffff;border-radius:10px;overflow:hidden;border:1px solid #e2e5ea;">

        <!-- Barra de destaque colorida no topo -->
        <tr>
          <td style="background-color:{colors['accent']};height:6px;line-height:6px;font-size:0;">&nbsp;</td>
        </tr>

        <!-- Corpo -->
        <tr>
          <td style="padding:28px 32px 8px 32px;">
            <table role="presentation" cellpadding="0" cellspacing="0">
              <tr>
                <td style="background-color:{colors['badge_bg']};color:{colors['badge_text']};font-size:12px;font-weight:700;letter-spacing:.04em;text-transform:uppercase;border-radius:20px;padding:6px 14px;">
                  {status_label}
                </td>
              </tr>
            </table>
            <h1 style="margin:16px 0 4px 0;font-size:20px;line-height:1.3;color:#1f2430;font-weight:700;">
              {doc_type}: Sefaz {uf}
            </h1>
          </td>
        </tr>

        <tr>
          <td style="padding:0 32px 20px 32px;">
            <p style="margin:0;font-size:14px;line-height:1.6;color:#4b5160;">
              De acordo com nosso sistema do Monitor Sefaz, {description}
            </p>
          </td>
        </tr>

        <!-- Detalhes -->
        <tr>
          <td style="padding:0 32px 24px 32px;">
            <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background-color:#f7f8fa;border-radius:8px;">
              <tr>
                <td style="padding:14px 18px;font-size:13px;color:#6b7280;width:50%;">Atualizado em</td>
                <td style="padding:14px 18px;font-size:13px;color:#1f2430;font-weight:600;text-align:right;">{dt_str}</td>
              </tr>
              <tr>
                <td style="padding:0 18px 14px 18px;font-size:13px;color:#6b7280;border-top:1px solid #e9eaee;">Tempo de resposta</td>
                <td style="padding:0 18px 14px 18px;font-size:13px;color:#1f2430;font-weight:600;text-align:right;border-top:1px solid #e9eaee;">{tempo_s}</td>
              </tr>
              <tr>
                <td style="padding:0 18px 14px 18px;font-size:13px;color:#6b7280;border-top:1px solid #e9eaee;vertical-align:top;">Afetado</td>
                <td style="padding:0 18px 14px 18px;font-size:13px;color:#1f2430;font-weight:600;text-align:right;border-top:1px solid #e9eaee;">
                  Autorizadores de {doc_type}<br>
                  <span style="display:inline-block;margin-top:4px;background-color:#eef1f5;color:#1f2430;font-size:12px;font-weight:700;border-radius:4px;padding:2px 8px;">{uf}</span>
                </td>
              </tr>
            </table>
          </td>
        </tr>

        <!-- Botao -->
        <tr>
          <td style="padding:0 32px 32px 32px;">
            <table role="presentation" cellpadding="0" cellspacing="0">
              <tr>
                <td>
                  <a href="{STATUS_PAGE_URL}" target="_blank"
                     style="display:inline-block;padding:12px 22px;font-size:13px;font-weight:700;color:#3059ba;text-decoration:none;border-radius:1px;">
                    Abrir página de status
                  </a>
                </td>
              </tr>
            </table>
          </td>
        </tr>

        <!-- Assinatura -->
        <tr>
          <td style="padding:20px 64px 56px 64px;border-top:1px solid #e9eaee;">
            <p style="margin:0 0 12px 0;font-size:13px;line-height:1.5;color:#4b5160;">
              Atenciosamente,<br>
              <strong>Suporte - A.T.I. Brasil</strong>
            </p>
            <img src="cid:{signature_cid}" alt="Suporte - A.T.I. Brasil" width="430" style="display:block;border:0;max-width:430px;height:auto;">
          </td>
        </tr>

      </table>

      <p style="max-width:560px;margin:16px 0 0 0;font-size:11px;color:#9aa0ab;text-align:center;">
        Alerta automático · {monitor_label}
      </p>
    </td>
  </tr>
</table>
</body>
</html>
"""
    return subject, html_body, plain_body


def send_email(cfg: dict, subject: str, html_body: str, plain_body: str) -> bool:
    smtp_cfg = cfg["smtp"]

    msg = MIMEMultipart("related")
    msg["Subject"] = subject
    msg["From"] = smtp_cfg["from_addr"]
    msg["To"] = ", ".join(cfg["to_addrs"])

    alt = MIMEMultipart("alternative")
    alt.attach(MIMEText(plain_body, "plain", "utf-8"))
    alt.attach(MIMEText(html_body, "html", "utf-8"))
    msg.attach(alt)

    if SIGNATURE_IMAGE_PATH.exists():
        with open(SIGNATURE_IMAGE_PATH, "rb") as f:
            img = MIMEImage(f.read())
        img.add_header("Content-ID", "<assinatura_ati>")
        img.add_header("Content-Disposition", "inline", filename=SIGNATURE_IMAGE_PATH.name)
        msg.attach(img)
    else:
        log.warning("Imagem de assinatura nao encontrada em %s", SIGNATURE_IMAGE_PATH)

    try:
        if smtp_cfg.get("use_ssl"):
            server = smtplib.SMTP_SSL(smtp_cfg["host"], smtp_cfg["port"], timeout=20)
        else:
            server = smtplib.SMTP(smtp_cfg["host"], smtp_cfg["port"], timeout=20)

        with server:
            if smtp_cfg.get("use_starttls"):
                server.starttls()
            username = smtp_cfg.get("username")
            password = os.environ.get("SEFAZ_MONITOR_SMTP_PASSWORD") or smtp_cfg.get("password")
            if username:
                server.login(username, password)
            server.sendmail(smtp_cfg["from_addr"], cfg["to_addrs"], msg.as_string())
        log.info("E-mail enviado: %s", subject)
        return True
    except Exception as exc:  # noqa: BLE001 - queremos logar qualquer falha de envio
        log.error("Falha ao enviar e-mail: %s", exc)
        return False


# ---------------------------------------------------------------------------
# Loop principal (uma execucao = uma checagem de todos os monitores)
# ---------------------------------------------------------------------------
def process_monitor(monitor: dict, cfg: dict, state: dict) -> None:
    key = monitor["worker_id"]
    label = monitor.get("label", key)

    record = fetch_worker_status(key)
    if record is None:
        log.warning("Sem dados para %s, pulando.", label)
        return

    category = classify(record)
    log.info(
        "%s -> status=%s tempo=%sms erro=%r",
        label, category, record.get("tempo"), record.get("erro"),
    )

    monitor_state = state.get(key, {})
    last_category = monitor_state.get("last_category")
    was_down = monitor_state.get("was_down", False)

    # --- Caso 1: servico caiu (muito_lento / timeout / erro) ---
    if category in ALERT_CATEGORIES:
        if not was_down:
            # Primeira vez que detectamos a falha -> avisa.
            _notify(cfg, state, key, label, monitor, category, record, was_down=True)
        else:
            # Ja esta fora do ar e ja avisamos -> NAO manda de novo,
            # so' quando voltar a operar normalmente (categoria "normal").
            log.info("%s continua indisponível (%s). Já notificado, aguardando normalização.", label, category)
            state[key] = {"last_category": category, "was_down": True}
        return

    # --- Caso 2: voltou ao normal depois de estar fora do ar -> avisa recuperacao ---
    if category == "normal" and was_down:
        record_recuperado = {**record, "datahora": record["datahora"]}
        _notify(cfg, state, key, label, monitor, "recuperado", record_recuperado, was_down=False)
        return

    # --- Caso 3: normal ou lento sem incidente em aberto -> nada a fazer ---
    state[key] = {"last_category": category, "was_down": was_down}


def _notify(cfg: dict, state: dict, key: str, label: str, monitor: dict, category: str, record: dict, was_down: bool) -> None:
    subject, html_body, plain_body = build_email(
        monitor_label=label,
        uf=monitor["uf"],
        doc_type=monitor["doc"],
        category=category,
        record=record,
    )
    if send_email(cfg, subject, html_body, plain_body):
        state[key] = {"last_category": category, "was_down": was_down}
    else:
        # Falhou o envio: mantem o estado anterior para tentar de novo na proxima execucao.
        state[key] = {"last_category": state.get(key, {}).get("last_category"), "was_down": state.get(key, {}).get("was_down", was_down)}


def main() -> None:
    cfg = load_config()
    state = load_state()

    for monitor in cfg["monitors"]:
        process_monitor(monitor, cfg, state)

    save_state(state)


if __name__ == "__main__":
    main()