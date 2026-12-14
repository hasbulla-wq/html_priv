import base64
import json
import os
import re
import secrets
import hashlib
import mimetypes
import shutil
from datetime import datetime, timezone
from flask import Flask, request, jsonify, abort, send_file
from werkzeug.utils import secure_filename

app = Flask(__name__)

# v3.5.2 - sob o gunicorn o logger do Flask herda WARNING e descartava os INFO.
import logging
app.logger.setLevel(logging.INFO)

DATA_DIR           = "/var/www/iob-fornecedores/data"
LINKS_DIR          = "/var/www/iob-fornecedores/links"
ATTACH_DIR         = "/var/www/iob-fornecedores/attachments"
DEVOLUCAO_DIR      = "/var/www/iob-fornecedores/devolucoes"
RASCUNHO_DIR       = "/var/www/iob-fornecedores/rascunhos"
MAX_PAYLOAD_BYTES  = 4 * 1024 * 1024   # 4 MB (apenas /api/submit) — v3.2
# Nota: antes era 512 KB, muito apertado. Um questionário completo com dezenas
# de checks, campos longos e referências a anexos (não os arquivos em si) chega
# perto de 200 KB, mas vale deixar folga ampla para evitar HTTP 413 silencioso.
MAX_DEVOLUCAO_BYTES = 2 * 1024 * 1024  # 2 MB para devoluções (respostas + comentários)
MAX_RASCUNHO_BYTES  = 512 * 1024   # 512 KB por rascunho

MAX_ATTACH_BYTES  = 25 * 1024 * 1024   # 25 MB por anexo (04/12/2026 — pedido Encarregada)

# Limite global do Flask: 30 MB (dá margem sobre os 25 MB do anexo).
# Sem isso, uploads multipart grandes podem ser interrompidos antes mesmo de chegar
# na nossa validação de tamanho, provocando "falha de rede" no front.
app.config['MAX_CONTENT_LENGTH'] = 30 * 1024 * 1024

# Tipos aceitos (allowlist). Chave: extensão. Valor: (mime esperado, lista de magic bytes).
ALLOWED_TYPES = {
    'pdf':  ('application/pdf',                                                           [b'%PDF-']),
    'png':  ('image/png',                                                                 [b'\x89PNG\r\n\x1a\n']),
    'jpg':  ('image/jpeg',                                                                [b'\xff\xd8\xff']),
    'jpeg': ('image/jpeg',                                                                [b'\xff\xd8\xff']),
    'docx': ('application/vnd.openxmlformats-officedocument.wordprocessingml.document',   [b'PK\x03\x04', b'PK\x05\x06', b'PK\x07\x08']),
    'xlsx': ('application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',         [b'PK\x03\x04', b'PK\x05\x06', b'PK\x07\x08']),
    'pptx': ('application/vnd.openxmlformats-officedocument.presentationml.presentation', [b'PK\x03\x04', b'PK\x05\x06', b'PK\x07\x08']),
    'zip':  ('application/zip',                                                           [b'PK\x03\x04', b'PK\x05\x06', b'PK\x07\x08']),
}

VALID_TOKEN      = re.compile(r'^[A-Za-z0-9_-]{8,32}$')
VALID_SUBMISSAO  = re.compile(r'^sub_[A-Za-z0-9_-]{10,32}$')
VALID_ATTACH_ID  = re.compile(r'^atch_[A-Za-z0-9_-]{10,32}$')
VALID_UPLOAD_ID  = re.compile(r'^up_[A-Za-z0-9_-]{10,40}$')
EMAIL_RE         = re.compile(r'^[^\s@]+@[^\s@]+\.[^\s@]+$')

# Upload chunked (JSON+base64) para contornar WAF em uploads multipart grandes.
# IMPORTANTE (05/12/2026): chunk reduzido de 768 KB para 384 KB porque o nginx
# público (ou o NPM na frente) rejeitava requests de ~1 MB com HTTP 503 ao
# tentar anexar arquivos acima de 10 MB. Com 384 KB bin → ~512 KB base64 + JSON,
# o request fica confortavelmente abaixo do client_max_body_size default (1 MB)
# de qualquer nginx não ajustado.
MAX_CHUNK_BYTES    = 384 * 1024      # ~384 KB de binário por chunk; base64 fica ~512 KB
MAX_CHUNK_JSON     = 1 * 1024 * 1024  # 1 MB — cobre base64 + JSON + metadados com margem
MAX_UPLOAD_CHUNKS  = 80              # 80 * 384 KB = 30 MB bruto; validação de 25 MB ocorre na consolidação


def _assinatura_ok(ext, conteudo):
    """Valida magic bytes. Para PDF a especificação (ISO 32000) permite que o
    cabeçalho %PDF- apareça em qualquer posição do primeiro 1 KB — vários
    geradores (scanners, assinadores digitais, alguns exports do Word) gravam
    bytes antes dele. Exigir posição 0 recusava PDFs válidos com HTTP 415."""
    _mime, assinaturas = ALLOWED_TYPES[ext]
    if ext == 'pdf':
        return b'%PDF-' in conteudo[:1024]
    return any(conteudo.startswith(sig) for sig in assinaturas)


def _extensao(nome):
    """Retorna a extensão em minúsculas sem o ponto, ou '' se não houver."""
    _, ext = os.path.splitext(nome or '')
    return ext.lower().lstrip('.')


@app.route("/api/submit", methods=["POST"])
def submit():
    # Validação de tamanho — v3.2: mensagem de erro útil para o fornecedor
    # ver no modal de resultado, não mais só um "Payload muito grande" genérico.
    tam = request.content_length or 0
    if tam and tam > MAX_PAYLOAD_BYTES:
        return jsonify({
            "error":       "Payload muito grande",
            "detalhe":     f"O envio tem {tam} bytes. O limite é {MAX_PAYLOAD_BYTES} bytes.",
            "codigo":      "PAYLOAD_TOO_LARGE",
        }), 413

    try:
        data = request.get_json(force=True, silent=True)
        if not data or not isinstance(data, dict):
            return jsonify({
                "error":   "JSON inválido",
                "codigo":  "JSON_INVALIDO",
            }), 400

        # Nome do arquivo baseado em timestamp + CNPJ sanitizado — v3.2
        # Antes estava lendo data["escopo"]["cnpj"], que nunca existe no payload
        # (a estrutura é respostas.campos["escopo.cnpj"]). Resultado: arquivos
        # eram gravados como "TIMESTAMP_.json" sem CNPJ, atrapalhando auditoria.
        respostas_campos = (data.get("respostas") or {}).get("campos") or {}
        cnpj_raw = (respostas_campos.get("escopo.cnpj")
                    or (data.get("escopo") or {}).get("cnpj")
                    or "")
        cnpj_digits = re.sub(r"[^0-9]", "", str(cnpj_raw))
        cnpj_tag = cnpj_digits if cnpj_digits else "sem-cnpj"
        ts = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
        filename = f"{ts}_{cnpj_tag}.json"
        filepath = os.path.join(DATA_DIR, filename)

        # Se o fornecedor abriu o questionário por um link curto, enriquece o JSON
        # com os dados do Contato IOB gravados em /links/<token>.json.
        meta_extra = {"received_at": ts, "ip": request.remote_addr}
        token = (data.get("_meta") or {}).get("submissao_token") or data.get("submissao_token")
        link_data = _dados_do_link(token) if token else None

        # v3.8 — Persiste SEMPRE o submissao_token no _meta quando ele veio no payload,
        # mesmo que o link não seja localizado neste momento. Antes, se por qualquer
        # motivo _dados_do_link falhasse (ex.: corrida com o PATCH, arquivo bloqueado,
        # permissão do systemd), o JSON gravado ficava SEM o token. O /api/historico
        # do analista então mostrava DOIS cards para o mesmo envio: um do link (ainda
        # "aguardando", porque o respostaFile também não foi atualizado) e outro da
        # resposta "órfã". Gravar o token no _meta destrava a deduplicação do histórico
        # e também o modo de exclusão por resposta órfã no DELETE.
        if token:
            meta_extra["submissao_token"] = token

        if link_data:
            meta_extra["contato_iob"] = {
                "prazo":       link_data.get("prazo", ""),
                "analista":    link_data.get("analista", ""),
                "email":       link_data.get("email", ""),
                "telefone":    link_data.get("telefone", ""),
                "ticket":      link_data.get("ticket", ""),
                "area":        link_data.get("area", ""),
                "envio":       link_data.get("envio", ""),
                "observacoes": link_data.get("observacoes", ""),
                "fornecedor":  link_data.get("fornecedor", ""),
            }

        # _meta vindo do payload é respeitado, mas o received_at/ip/contato_iob do servidor prevalecem
        meta_merged = {**(data.get("_meta") or {}), **meta_extra}
        payload = {**data, "_meta": meta_merged}

        # Grava a resposta ANTES de tentar vincular ao link. Mesmo que a atualização
        # do link falhe (ex.: systemd ReadWritePaths sem /links), a resposta já
        # está persistida em /data e aparece no /api/responses.
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(filepath, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        try:
            tam_gravado = os.path.getsize(filepath)
        except Exception:
            tam_gravado = -1

        # v3.2: log INFO em TODO submit bem-sucedido. Antes só havia WARNING
        # quando falhava a vinculação ao link, então era impossível auditar
        # "este POST chegou no servidor?". Agora o journalctl mostra tudo.
        app.logger.info(
            'Resposta gravada: file=%s token=%s bytes=%s radios=%d checks=%d campos=%d',
            filename, token or '(sem-token)', tam_gravado,
            len((data.get("respostas") or {}).get("radios")   or {}),
            len((data.get("respostas") or {}).get("checks")   or []),
            len((data.get("respostas") or {}).get("campos")   or {}),
        )

        # Vincula a resposta ao link, para que o histórico marque o status como "Recebida"
        link_vinculado = False
        if token and link_data is not None:
            try:
                link_path = os.path.join(LINKS_DIR, token + '.json')
                link_data['respostaFile'] = filename
                link_data['recebidaEm']   = datetime.now(timezone.utc).isoformat()
                with open(link_path, 'w', encoding='utf-8') as f:
                    json.dump(link_data, f, ensure_ascii=False, indent=2)
                link_vinculado = True
            except Exception as e:
                app.logger.warning('Falha ao vincular resposta ao link %s: %s', token, e)

        return jsonify({
            "status":          "ok",
            "id":              filename,
            "bytes":           tam_gravado,
            "link_vinculado":  link_vinculado,
            "token":           token or "",
        }), 201

    except Exception as e:
        app.logger.error("Erro ao salvar resposta: %s", e)
        return jsonify({
            "error":   "Erro interno",
            "codigo":  "ERRO_INTERNO",
            "detalhe": str(e),
        }), 500


@app.route("/api/responses", methods=["GET"])
def list_responses():
    """Endpoint interno — listagem de respostas salvas."""
    files = sorted(os.listdir(DATA_DIR), reverse=True)
    return jsonify({"total": len(files), "files": files}), 200


# ── Parecer do analista ─────────────────────────────────────────────────────
# Atualiza, dentro do JSON de resposta existente, o campo "parecer" com a
# decisão final do analista. É chamado pelo front do analista cada vez que
# o parecer é salvo (decisão ou justificativa alterada). O histórico lê daqui.

VALID_RESPONSE_FILENAME = re.compile(r'^[\w\-]+\.json$')


@app.route('/api/parecer/<filename>', methods=['POST'])
def salvar_parecer(filename):
    if not VALID_RESPONSE_FILENAME.match(filename):
        return jsonify({'error': 'Nome inválido'}), 400
    body = request.get_json(silent=True) or {}
    decisao       = (body.get('decisao') or '').strip()
    justificativa = (body.get('justificativa') or '').strip()
    atualizado_por = (body.get('atualizadoPor') or '').strip() or '(desconhecido)'
    # finalizar=True marca a avaliação como concluída; finalizar=False a reabre
    finalizar = body.get('finalizar', None)

    if decisao and decisao not in ('recomendada', 'recomendada-ressalvas', 'nao-recomendada'):
        return jsonify({'error': 'Decisão inválida'}), 400
    if len(justificativa) > 4000:
        return jsonify({'error': 'Justificativa muito longa'}), 400
    if finalizar is True and not decisao:
        return jsonify({'error': 'Selecione um parecer antes de finalizar a análise'}), 400

    path = os.path.join(DATA_DIR, filename)
    if not os.path.isfile(path):
        return jsonify({'error': 'Arquivo não encontrado'}), 404

    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        parecer_atual = data.get('parecer') or {}
        agora_iso = datetime.now(timezone.utc).isoformat()
        novo_parecer = {
            'decisao':       decisao,
            'justificativa': justificativa,
            'atualizadoEm':  agora_iso,
            'atualizadoPor': atualizado_por,
            # Preserva a conclusão anterior quando o campo finalizar não vem no payload
            'concluidaEm':   parecer_atual.get('concluidaEm', ''),
            'concluidaPor':  parecer_atual.get('concluidaPor', ''),
        }
        if finalizar is True:
            novo_parecer['concluidaEm']  = agora_iso
            novo_parecer['concluidaPor'] = atualizado_por
            acao = 'finalizou'
        elif finalizar is False:
            novo_parecer['concluidaEm']  = ''
            novo_parecer['concluidaPor'] = ''
            acao = 'reabriu'
        else:
            acao = 'salvou_rascunho'
        data['parecer'] = novo_parecer
        # Timeline de ações (04/12/2026): também espelhada aqui pra coerência com app.py
        acoes = data.get('acoes') or []
        acoes.append({
            'quando':  agora_iso,
            'por':     atualizado_por,
            'acao':    acao,
            'decisao': decisao or '',
        })
        data['acoes'] = acoes[-150:]
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        app.logger.info('Parecer salvo em %s: %s (finalizar=%s, acao=%s, por=%s)',
                        filename, decisao or '(em branco)', finalizar, acao, atualizado_por)
        return jsonify({'status': 'ok', 'acao': acao, 'quando': agora_iso}), 200
    except Exception as e:
        app.logger.error('Erro ao salvar parecer em %s: %s', filename, e)
        return jsonify({'error': 'Erro interno'}), 500


@app.route("/api/health")
def health():
    return jsonify({"status": "ok"}), 200


# ── Links curtos para o fornecedor ──────────────────────────────────────────
# Gera um token opaco (~64 bits de entropia) e guarda {prazo, analista, email}
# em /var/www/iob-fornecedores/links/<token>.json. O fornecedor acessa
# fornecedores.iob.com.br/?t=<token> e o front-end busca os dados aqui.
# Nenhum dado pessoal trafega na URL.

@app.route('/api/link', methods=['POST'])
def create_link():
    try:
        body = request.get_json(silent=True) or {}
        prazo       = (body.get('prazo')       or '').strip()
        analista    = (body.get('analista')    or '').strip()
        email       = (body.get('email')       or '').strip()
        telefone    = (body.get('telefone')    or '').strip()
        ticket      = (body.get('ticket')      or '').strip()
        area        = (body.get('area')        or '').strip()
        envio       = (body.get('envio')       or '').strip()
        observacoes = (body.get('observacoes') or '').strip()
        fornecedor  = (body.get('fornecedor')  or '').strip()

        if not prazo or not re.match(r'^\d{4}-\d{2}-\d{2}$', prazo):
            return jsonify({'error': 'Prazo inválido (esperado YYYY-MM-DD)'}), 400
        if not analista and not email:
            return jsonify({'error': 'Informe analista ou e-mail'}), 400
        if email and not EMAIL_RE.match(email):
            return jsonify({'error': 'E-mail inválido'}), 400
        if len(analista) > 120 or len(email) > 160 or len(telefone) > 40:
            return jsonify({'error': 'Campo muito longo'}), 400
        if len(ticket) > 80 or len(area) > 160 or len(observacoes) > 2000 or len(fornecedor) > 160:
            return jsonify({'error': 'Campo muito longo'}), 400
        if envio and not re.match(r'^\d{4}-\d{2}-\d{2}$', envio):
            return jsonify({'error': 'Data de envio inválida'}), 400

        os.makedirs(LINKS_DIR, exist_ok=True)

        # Gera token com retry por colisão (praticamente nula com 64 bits)
        for _ in range(5):
            token = secrets.token_urlsafe(8).rstrip('=')
            dest = os.path.join(LINKS_DIR, token + '.json')
            if not os.path.exists(dest):
                break
        else:
            return jsonify({'error': 'Falha ao gerar token'}), 500

        payload = {
            'prazo':         prazo,
            'analista':      analista,
            'email':         email,
            'telefone':      telefone,
            'ticket':        ticket,
            'area':          area,
            'envio':         envio,
            'observacoes':   observacoes,
            'fornecedor':    fornecedor,
            'createdAt':     datetime.now(timezone.utc).isoformat(),
            'respostaFile':  '',  # Preenchido pelo /api/submit quando o fornecedor envia
        }
        with open(dest, 'w', encoding='utf-8') as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)

        app.logger.info('Link criado: %s (prazo=%s, ticket=%s, fornecedor=%s)', token, prazo, ticket, fornecedor)
        return jsonify({'token': token}), 201

    except Exception as e:
        app.logger.error('Erro em create_link: %s', e)
        return jsonify({'error': 'Erro interno'}), 500


@app.route('/api/link/<token>')
def get_link(token):
    if not VALID_TOKEN.match(token):
        abort(400)
    path = os.path.join(LINKS_DIR, token + '.json')
    if not os.path.isfile(path):
        abort(404)
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        return jsonify({
            'prazo':       data.get('prazo', ''),
            'analista':    data.get('analista', ''),
            'email':       data.get('email', ''),
            'telefone':    data.get('telefone', ''),
            'ticket':      data.get('ticket', ''),
            'area':        data.get('area', ''),
            'envio':       data.get('envio', ''),
            'observacoes': data.get('observacoes', ''),
            'fornecedor':  data.get('fornecedor', ''),
        }), 200
    except Exception as e:
        app.logger.error('Erro ao ler link %s: %s', token, e)
        return jsonify({'error': 'Erro interno'}), 500


@app.route('/api/link/<token>', methods=['PATCH'])
def patch_link(token):
    """Permite ao analista alterar o prazo (e opcionalmente observações) de
    um link já gerado, sem precisar criar um novo. Útil quando o fornecedor
    pede prorrogação ou quando o analista precisa ajustar o contexto."""
    if not VALID_TOKEN.match(token):
        return jsonify({'error': 'Token inválido'}), 400
    path = os.path.join(LINKS_DIR, token + '.json')
    if not os.path.isfile(path):
        return jsonify({'error': 'Link não encontrado'}), 404

    body = request.get_json(silent=True) or {}
    novo_prazo       = (body.get('prazo')       or '').strip()
    novo_observacoes = body.get('observacoes')  # pode ser string vazia
    atualizado_por   = (body.get('atualizadoPor') or '').strip() or '(desconhecido)'

    if novo_prazo and not re.match(r'^\d{4}-\d{2}-\d{2}$', novo_prazo):
        return jsonify({'error': 'Prazo inválido'}), 400
    if novo_observacoes is not None and len(str(novo_observacoes)) > 2000:
        return jsonify({'error': 'Observações muito longas'}), 400

    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        if novo_prazo:
            data['prazo'] = novo_prazo
        if novo_observacoes is not None:
            data['observacoes'] = str(novo_observacoes).strip()
        data['atualizadoEm']  = datetime.now(timezone.utc).isoformat()
        data['atualizadoPor'] = atualizado_por
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        app.logger.info('Link atualizado: %s (novo prazo=%s)', token, novo_prazo or '(mantido)')
        return jsonify({'status': 'ok'}), 200
    except Exception as e:
        app.logger.error('Erro em patch_link %s: %s', token, e)
        return jsonify({'error': 'Erro interno'}), 500


def _dados_do_link(token):
    """Lê os dados do analista gravados no link, se o token for válido."""
    if not token or not VALID_TOKEN.match(token):
        return None
    path = os.path.join(LINKS_DIR, token + '.json')
    if not os.path.isfile(path):
        return None
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return None


# ── Rascunho persistido por token ───────────────────────────────────────────
# O fornecedor pode fechar o navegador no meio da avaliação e reabrir o link
# em outro momento (ou outro dispositivo). O rascunho guarda o que ele já
# preencheu para que a avaliação não precise ser refeita do zero.

@app.route('/api/rascunho/<token>', methods=['POST'])
def gravar_rascunho(token):
    if not token or not VALID_TOKEN.match(token):
        return jsonify({'error': 'Token inválido'}), 400
    if request.content_length and request.content_length > MAX_RASCUNHO_BYTES:
        return jsonify({'error': 'Payload muito grande'}), 413
    body = request.get_json(silent=True) or {}
    respostas = body.get('respostas') or {}
    if not isinstance(respostas, dict):
        return jsonify({'error': 'Formato inválido'}), 400

    # Só grava rascunho para tokens válidos (link ainda existe)
    if not _dados_do_link(token):
        return jsonify({'error': 'Link não encontrado'}), 404

    try:
        os.makedirs(RASCUNHO_DIR, exist_ok=True)
        payload = {
            'token':     token,
            'respostas': respostas,
            'anexos':    body.get('anexos') or {},
            'salvoEm':   datetime.now(timezone.utc).isoformat(),
        }
        dest = os.path.join(RASCUNHO_DIR, token + '.json')
        with open(dest, 'w', encoding='utf-8') as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        return jsonify({'status': 'ok', 'salvoEm': payload['salvoEm']}), 200
    except Exception as e:
        app.logger.error('Erro ao gravar rascunho %s: %s', token, e)
        return jsonify({'error': 'Erro interno'}), 500


@app.route('/api/rascunho/<token>', methods=['GET'])
def ler_rascunho(token):
    if not token or not VALID_TOKEN.match(token):
        return jsonify({'error': 'Token inválido'}), 400
    path = os.path.join(RASCUNHO_DIR, token + '.json')
    if not os.path.isfile(path):
        return jsonify({'status': 'nenhum_rascunho'}), 404
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return jsonify(json.load(f)), 200
    except Exception as e:
        app.logger.error('Erro ao ler rascunho %s: %s', token, e)
        return jsonify({'error': 'Erro interno'}), 500


@app.route('/api/rascunho/<token>', methods=['DELETE'])
def apagar_rascunho(token):
    """Chamado após envio com sucesso — libera o espaço do rascunho."""
    if not token or not VALID_TOKEN.match(token):
        return jsonify({'error': 'Token inválido'}), 400
    path = os.path.join(RASCUNHO_DIR, token + '.json')
    if not os.path.isfile(path):
        return jsonify({'status': 'ok'}), 200
    try:
        os.remove(path)
        return jsonify({'status': 'ok'}), 200
    except Exception as e:
        app.logger.error('Erro ao remover rascunho %s: %s', token, e)
        return jsonify({'error': 'Erro interno'}), 500


@app.route('/api/submit-status/<token>', methods=['GET'])
def submit_status(token):
    """v3.2 — endpoint de diagnóstico, SEM dados pessoais no retorno.
    Permite ao analista (ou ao próprio time de infra) consultar se um envio
    para um determinado token já foi persistido em disco. Útil quando o
    fornecedor diz "enviei" mas a avaliação não aparece no histórico."""
    if not token or not VALID_TOKEN.match(token):
        return jsonify({'error': 'Token inválido'}), 400
    link = _dados_do_link(token)
    if not link:
        return jsonify({'status': 'link_inexistente'}), 404
    filename = (link.get('respostaFile') or '').strip()
    recebida_em = link.get('recebidaEm') or ''
    if filename and re.match(r'^[\w\-]+\.json$', filename):
        resp_path = os.path.join(DATA_DIR, filename)
        if os.path.isfile(resp_path):
            try:
                tam = os.path.getsize(resp_path)
            except Exception:
                tam = -1
            return jsonify({
                'status':      'resposta_recebida',
                'filename':    filename,
                'recebidaEm':  recebida_em,
                'bytes':       tam,
            }), 200
        else:
            return jsonify({
                'status':   'link_aponta_arquivo_ausente',
                'filename': filename,
            }), 200
    return jsonify({
        'status':      'aguardando_envio',
        'criadoEm':    link.get('createdAt') or '',
    }), 200


@app.route('/api/resposta-por-token/<token>', methods=['GET'])
def resposta_por_token(token):
    """Devolve a resposta já enviada pelo fornecedor para um determinado link.
    Serve para que o próprio fornecedor, ao reabrir o link em outro navegador
    ou após limpar o cache, encontre a avaliação pré-preenchida e em modo
    somente leitura. Retorna 404 quando o fornecedor ainda não enviou nada."""
    if not token or not VALID_TOKEN.match(token):
        return jsonify({'error': 'Token inválido'}), 400
    link = _dados_do_link(token)
    if not link:
        return jsonify({'error': 'Link não encontrado'}), 404
    filename = (link.get('respostaFile') or '').strip()
    if not filename or not re.match(r'^[\w\-]+\.json$', filename):
        return jsonify({'status': 'nenhuma_resposta'}), 404
    path = os.path.join(DATA_DIR, filename)
    if not os.path.isfile(path):
        return jsonify({'status': 'nenhuma_resposta'}), 404
    try:
        with open(path, 'r', encoding='utf-8') as f:
            resposta = json.load(f)
        # Devolve o payload completo (respostas, anexos, _meta, parecer)
        # para o front do fornecedor renderizar o questionário preenchido.
        return jsonify({
            'filename':    filename,
            'recebidaEm':  link.get('recebidaEm') or '',
            'payload':     resposta,
        }), 200
    except Exception as e:
        app.logger.error('Erro em resposta_por_token %s: %s', token, e)
        return jsonify({'error': 'Erro interno'}), 500


# ── Anexos do questionário ──────────────────────────────────────────────────
# Cada submissão (identificada por sub_<token>, gerado no front do fornecedor)
# tem sua própria pasta em /var/www/iob-fornecedores/attachments/<sub_id>/.
# Arquivos: <atch_id>__<nome-sanitizado-original>
# Metadados ficam no JSON de resposta final.

@app.route('/api/attachment/<sub_id>', methods=['POST'])
def upload_attachment(sub_id):
    if not VALID_SUBMISSAO.match(sub_id):
        return jsonify({'error': 'ID de submissão inválido'}), 400

    if 'file' not in request.files:
        return jsonify({'error': 'Campo "file" ausente'}), 400

    f = request.files['file']
    nome_original = (f.filename or '').strip()
    if not nome_original:
        return jsonify({'error': 'Nome do arquivo vazio'}), 400

    ext = _extensao(nome_original)
    if ext not in ALLOWED_TYPES:
        return jsonify({'error': 'Tipo não permitido (aceitos: ' + ', '.join(sorted(ALLOWED_TYPES.keys())) + ')'}), 415

    # Lê o arquivo todo em memória controlada (até MAX_ATTACH_BYTES = 25 MB)
    try:
        f.stream.seek(0, os.SEEK_END)
        tamanho = f.stream.tell()
        f.stream.seek(0)
    except Exception:
        tamanho = 0

    if tamanho == 0:
        return jsonify({'error': 'Arquivo vazio'}), 400
    if tamanho > MAX_ATTACH_BYTES:
        return jsonify({'error': 'Arquivo excede 25 MB'}), 413

    conteudo = f.stream.read(MAX_ATTACH_BYTES + 1)
    if len(conteudo) > MAX_ATTACH_BYTES:
        return jsonify({'error': 'Arquivo excede 25 MB'}), 413

    # Validação por magic bytes — não confia no mimetype do browser
    mime_esperado = ALLOWED_TYPES[ext][0]
    if not _assinatura_ok(ext, conteudo):
        return jsonify({'error': 'Conteúdo não corresponde à extensão'}), 415

    # Gera id do anexo + nome final sanitizado
    nome_safe = secure_filename(nome_original) or ('arquivo.' + ext)
    if not nome_safe.lower().endswith('.' + ext):
        nome_safe = nome_safe + '.' + ext

    pasta = os.path.join(ATTACH_DIR, sub_id)
    try:
        os.makedirs(pasta, exist_ok=True)
    except Exception as e:
        app.logger.error('Erro ao criar pasta de anexos %s: %s', pasta, e)
        return jsonify({'error': 'Erro interno'}), 500

    for _ in range(5):
        atch_id = 'atch_' + secrets.token_urlsafe(10).rstrip('=')
        dest = os.path.join(pasta, atch_id + '__' + nome_safe)
        if not os.path.exists(dest):
            break
    else:
        return jsonify({'error': 'Falha ao gerar id'}), 500

    try:
        with open(dest, 'wb') as out:
            out.write(conteudo)
    except Exception as e:
        app.logger.error('Erro ao gravar anexo %s: %s', dest, e)
        return jsonify({'error': 'Erro interno ao gravar'}), 500

    sha = hashlib.sha256(conteudo).hexdigest()
    app.logger.info('Anexo salvo: %s/%s (%d bytes)', sub_id, atch_id, tamanho)

    return jsonify({
        'id':       atch_id,
        'nome':     nome_original,
        'tamanho':  tamanho,
        'mime':     mime_esperado,
        'hash':     'sha256:' + sha,
    }), 201


# ---------------------------------------------------------------------------
# Upload chunked JSON+base64 — contorna o WAF do Cloudflare, que bloqueia
# alguns POSTs multipart/form-data com PDFs grandes (falso positivo OWASP).
# Mantém a mesma validação de magic bytes e o mesmo limite de 25 MB.
# ---------------------------------------------------------------------------

def _pasta_tmp_upload(sub_id, upload_id):
    return os.path.join(ATTACH_DIR, sub_id, '_tmp_' + upload_id)


@app.route('/api/attachment-chunk/<sub_id>', methods=['POST'])
def upload_attachment_chunk(sub_id):
    if not VALID_SUBMISSAO.match(sub_id):
        return jsonify({'error': 'ID de submissão inválido'}), 400

    # Rejeita payload maior que o teto do chunk (protege contra JSON gigante)
    cl = request.content_length or 0
    if cl > MAX_CHUNK_JSON:
        return jsonify({'error': 'Chunk excede limite'}), 413

    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({'error': 'JSON inválido'}), 400

    upload_id = (body.get('uploadId') or '').strip()
    if not VALID_UPLOAD_ID.match(upload_id):
        return jsonify({'error': 'uploadId inválido'}), 400

    try:
        seq   = int(body.get('seq'))
        total = int(body.get('total'))
    except (TypeError, ValueError):
        return jsonify({'error': 'seq/total inválidos'}), 400

    if total < 1 or total > MAX_UPLOAD_CHUNKS:
        return jsonify({'error': 'total fora do intervalo'}), 400
    if seq < 0 or seq >= total:
        return jsonify({'error': 'seq fora do intervalo'}), 400

    nome_original = (body.get('nome') or '').strip()
    if not nome_original:
        return jsonify({'error': 'Nome do arquivo vazio'}), 400

    ext = _extensao(nome_original)
    if ext not in ALLOWED_TYPES:
        return jsonify({'error': 'Tipo não permitido (aceitos: ' + ', '.join(sorted(ALLOWED_TYPES.keys())) + ')'}), 415

    data_b64 = body.get('dataB64') or ''
    try:
        chunk_bin = base64.b64decode(data_b64, validate=True)
    except Exception:
        return jsonify({'error': 'base64 inválido'}), 400
    if not chunk_bin:
        return jsonify({'error': 'chunk vazio'}), 400
    if len(chunk_bin) > MAX_CHUNK_BYTES:
        return jsonify({'error': 'chunk excede limite'}), 413

    # v3.5.2 — log de diagnóstico: permite cruzar com o access.log do nginx/NPM.
    # Se o front reporta 503 no bloco N e aqui só aparece até o bloco N-1, o
    # bloqueio aconteceu ANTES do Flask (Cloudflare / NPM / nginx limit_req).
    if seq == 0 or seq == total - 1 or seq % 10 == 0:
        app.logger.info('Chunk recebido: %s/%s seq=%d/%d bytes=%d ext=%s',
                        sub_id, upload_id, seq + 1, total, len(chunk_bin), ext)

    pasta_final = os.path.join(ATTACH_DIR, sub_id)
    pasta_tmp   = _pasta_tmp_upload(sub_id, upload_id)
    try:
        os.makedirs(pasta_tmp, exist_ok=True)
    except Exception as e:
        app.logger.error('Erro ao criar pasta tmp %s: %s', pasta_tmp, e)
        return jsonify({'error': 'Erro interno'}), 500

    chunk_path = os.path.join(pasta_tmp, '%04d.bin' % seq)
    try:
        with open(chunk_path, 'wb') as out:
            out.write(chunk_bin)
    except Exception as e:
        app.logger.error('Erro ao gravar chunk %s: %s', chunk_path, e)
        return jsonify({'error': 'Erro interno'}), 500

    # Se ainda não é o último chunk, só confirma o pedaço
    if seq < total - 1:
        return jsonify({'status': 'chunk-ok', 'seq': seq, 'total': total}), 202

    # Último chunk: consolida
    try:
        os.makedirs(pasta_final, exist_ok=True)
    except Exception as e:
        app.logger.error('Erro ao criar pasta de anexos %s: %s', pasta_final, e)
        return jsonify({'error': 'Erro interno'}), 500

    # Verifica que todos os chunks estão presentes
    partes = []
    tamanho_total = 0
    for i in range(total):
        p = os.path.join(pasta_tmp, '%04d.bin' % i)
        if not os.path.exists(p):
            shutil.rmtree(pasta_tmp, ignore_errors=True)
            return jsonify({'error': 'chunk %d ausente' % i}), 400
        partes.append(p)
        tamanho_total += os.path.getsize(p)
        if tamanho_total > MAX_ATTACH_BYTES:
            shutil.rmtree(pasta_tmp, ignore_errors=True)
            return jsonify({'error': 'Arquivo excede 25 MB'}), 413

    # Monta o binário completo em memória controlada
    try:
        conteudo = bytearray()
        for p in partes:
            with open(p, 'rb') as inp:
                conteudo.extend(inp.read())
        conteudo = bytes(conteudo)
    except Exception as e:
        shutil.rmtree(pasta_tmp, ignore_errors=True)
        app.logger.error('Erro ao montar upload %s: %s', upload_id, e)
        return jsonify({'error': 'Erro interno'}), 500

    # Mesma validação por magic bytes do endpoint multipart
    mime_esperado = ALLOWED_TYPES[ext][0]
    if not _assinatura_ok(ext, conteudo):
        shutil.rmtree(pasta_tmp, ignore_errors=True)
        return jsonify({'error': 'Conteúdo não corresponde à extensão'}), 415

    nome_safe = secure_filename(nome_original) or ('arquivo.' + ext)
    if not nome_safe.lower().endswith('.' + ext):
        nome_safe = nome_safe + '.' + ext

    for _ in range(5):
        atch_id = 'atch_' + secrets.token_urlsafe(10).rstrip('=')
        dest = os.path.join(pasta_final, atch_id + '__' + nome_safe)
        if not os.path.exists(dest):
            break
    else:
        shutil.rmtree(pasta_tmp, ignore_errors=True)
        return jsonify({'error': 'Falha ao gerar id'}), 500

    try:
        with open(dest, 'wb') as out:
            out.write(conteudo)
    except Exception as e:
        shutil.rmtree(pasta_tmp, ignore_errors=True)
        app.logger.error('Erro ao gravar anexo %s: %s', dest, e)
        return jsonify({'error': 'Erro interno ao gravar'}), 500

    shutil.rmtree(pasta_tmp, ignore_errors=True)

    sha = hashlib.sha256(conteudo).hexdigest()
    app.logger.info('Anexo (chunked) salvo: %s/%s (%d bytes, %d chunks)',
                    sub_id, atch_id, tamanho_total, total)

    return jsonify({
        'id':       atch_id,
        'nome':     nome_original,
        'tamanho':  tamanho_total,
        'mime':     mime_esperado,
        'hash':     'sha256:' + sha,
    }), 201


def _localizar_anexo(sub_id, atch_id):
    """Devolve o caminho completo do anexo, ou None se não existir."""
    if not VALID_SUBMISSAO.match(sub_id) or not VALID_ATTACH_ID.match(atch_id):
        return None
    pasta = os.path.join(ATTACH_DIR, sub_id)
    if not os.path.isdir(pasta):
        return None
    prefixo = atch_id + '__'
    for arq in os.listdir(pasta):
        if arq.startswith(prefixo):
            return os.path.join(pasta, arq)
    return None


@app.route('/api/attachment/<sub_id>/<atch_id>')
@app.route('/api/attachment/<sub_id>/<atch_id>/<path:_nome>')
def download_attachment(sub_id, atch_id, _nome=None):
    """Serve o anexo. O <_nome> é opcional e só serve para o browser mostrar
    o nome original na barra de endereço — a origem é sempre o arquivo em disco."""
    caminho = _localizar_anexo(sub_id, atch_id)
    if not caminho:
        abort(404)
    ext = _extensao(caminho)
    mime = ALLOWED_TYPES.get(ext, (None, None))[0] or mimetypes.guess_type(caminho)[0] or 'application/octet-stream'
    nome_download = os.path.basename(caminho).split('__', 1)[-1]
    resp = send_file(caminho, mimetype=mime, as_attachment=False, download_name=nome_download)
    resp.headers['Content-Disposition']    = 'inline; filename="' + nome_download + '"'
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    resp.headers['Cache-Control']          = 'private, no-store'
    return resp


@app.route('/api/attachment/<sub_id>/<atch_id>', methods=['DELETE'])
def delete_attachment(sub_id, atch_id):
    """Permite ao fornecedor remover um anexo que selecionou errado,
    enquanto ainda não finalizou o questionário."""
    caminho = _localizar_anexo(sub_id, atch_id)
    if not caminho:
        abort(404)
    try:
        os.remove(caminho)
        app.logger.info('Anexo removido: %s/%s', sub_id, atch_id)
        return jsonify({'status': 'ok'}), 200
    except Exception as e:
        app.logger.error('Erro ao remover anexo %s: %s', caminho, e)
        return jsonify({'error': 'Erro interno'}), 500


# ── Devolução ao fornecedor ─────────────────────────────────────────────────
# O analista revisa a avaliação enviada, deixa comentários nas perguntas que
# precisam de ajuste e devolve. O fornecedor, ao reabrir o link, encontra as
# respostas pré-preenchidas e os comentários visíveis para corrigir.

@app.route('/api/devolvida/<sub_id>', methods=['POST'])
def gravar_devolucao(sub_id):
    if not VALID_SUBMISSAO.match(sub_id):
        return jsonify({'error': 'ID de submissão inválido'}), 400
    if request.content_length and request.content_length > MAX_DEVOLUCAO_BYTES:
        return jsonify({'error': 'Payload muito grande'}), 413
    body = request.get_json(silent=True) or {}
    respostas    = body.get('respostas')    or {}
    comentarios  = body.get('comentarios')  or {}
    if not isinstance(respostas, dict) or not isinstance(comentarios, dict):
        return jsonify({'error': 'Formato inválido'}), 400
    try:
        os.makedirs(DEVOLUCAO_DIR, exist_ok=True)
        payload = {
            'submissao_id': sub_id,
            'respostas':    respostas,
            'comentarios':  comentarios,
            'devolvidaEm':  datetime.now(timezone.utc).isoformat(),
        }
        dest = os.path.join(DEVOLUCAO_DIR, sub_id + '.json')
        with open(dest, 'w', encoding='utf-8') as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        app.logger.info('Devolução gravada: %s (%d comentários)', sub_id, len(comentarios))
        return jsonify({'status': 'ok'}), 201
    except Exception as e:
        app.logger.error('Erro ao gravar devolução %s: %s', sub_id, e)
        return jsonify({'error': 'Erro interno'}), 500


@app.route('/api/devolvida/<sub_id>', methods=['GET'])
def ler_devolucao(sub_id):
    if not VALID_SUBMISSAO.match(sub_id):
        return jsonify({'error': 'ID de submissão inválido'}), 400
    path = os.path.join(DEVOLUCAO_DIR, sub_id + '.json')
    if not os.path.isfile(path):
        # Sem devolução pendente — fluxo normal
        return jsonify({'status': 'none'}), 404
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return jsonify(json.load(f)), 200
    except Exception as e:
        app.logger.error('Erro ao ler devolução %s: %s', sub_id, e)
        return jsonify({'error': 'Erro interno'}), 500


@app.route('/api/devolvida/<sub_id>', methods=['DELETE'])
def apagar_devolucao(sub_id):
    """Chamado quando o fornecedor envia a correção — remove a devolução pendente."""
    if not VALID_SUBMISSAO.match(sub_id):
        return jsonify({'error': 'ID de submissão inválido'}), 400
    path = os.path.join(DEVOLUCAO_DIR, sub_id + '.json')
    if not os.path.isfile(path):
        return jsonify({'status': 'ok'}), 200
    try:
        os.remove(path)
        app.logger.info('Devolução removida: %s', sub_id)
        return jsonify({'status': 'ok'}), 200
    except Exception as e:
        app.logger.error('Erro ao remover devolução %s: %s', sub_id, e)
        return jsonify({'error': 'Erro interno'}), 500
