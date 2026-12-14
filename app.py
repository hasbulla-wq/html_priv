import os, json, re, shutil, logging, secrets, mimetypes
from datetime import datetime, timezone
from flask import Flask, jsonify, abort, request, send_file

app = Flask(__name__)
DATA_DIR           = '/var/www/iob-fornecedores/data'
ARCHIVE_DIR        = '/var/www/iob-fornecedores/arquivo-morto'
LINKS_DIR          = '/var/www/iob-fornecedores/links'
ATTACH_DIR         = '/var/www/iob-fornecedores/attachments'
ATTACH_ARCHIVE_DIR = '/var/www/iob-fornecedores/arquivo-morto/attachments'
DEVOLUCAO_DIR      = '/var/www/iob-fornecedores/devolucoes'
LOGS_DIR           = '/var/www/iob-fornecedores/logs'
EXCLUSOES_LOG      = os.path.join(LOGS_DIR, 'exclusoes.jsonl')
MANIFEST           = os.path.join(ARCHIVE_DIR, '.manifest.json')

logging.basicConfig(level=logging.INFO)

VALID_FILENAME   = re.compile(r'^[\w\-]+\.json$')
VALID_TOKEN      = re.compile(r'^[A-Za-z0-9_-]{8,32}$')
VALID_SUBMISSAO  = re.compile(r'^sub_[A-Za-z0-9_-]{10,32}$')
VALID_ATTACH_ID  = re.compile(r'^atch_[A-Za-z0-9_-]{10,32}$')
EMAIL_RE         = re.compile(r'^[^\s@]+@[^\s@]+\.[^\s@]+$')

MIME_POR_EXT = {
    'pdf':  'application/pdf',
    'png':  'image/png',
    'jpg':  'image/jpeg',
    'jpeg': 'image/jpeg',
    'docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    'xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    'pptx': 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
    'zip':  'application/zip',
}


def _read_manifest():
    if not os.path.isfile(MANIFEST):
        return {}
    try:
        with open(MANIFEST, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return {}


def _write_manifest(data):
    os.makedirs(ARCHIVE_DIR, exist_ok=True)
    with open(MANIFEST, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def _sub_id_do_json(path):
    """Lê um JSON de resposta e devolve o submissao_id gravado em _meta, ou None."""
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        sid = (data.get('_meta') or {}).get('submissao_id') or data.get('submissao_id')
        if sid and VALID_SUBMISSAO.match(str(sid)):
            return sid
    except Exception:
        pass
    return None


def _mover_pasta_anexos(sub_id, origem_base, destino_base):
    """Move origem_base/<sub_id>/ → destino_base/<sub_id>/ se existir. Silencioso em caso de ausência."""
    if not sub_id:
        return
    src = os.path.join(origem_base, sub_id)
    dst = os.path.join(destino_base, sub_id)
    if not os.path.isdir(src):
        return
    try:
        os.makedirs(destino_base, exist_ok=True)
        if os.path.isdir(dst):
            ts = datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')
            dst = os.path.join(destino_base, f'{ts}_{sub_id}')
        shutil.move(src, dst)
        app.logger.info('Anexos movidos: %s → %s', src, dst)
    except Exception as e:
        app.logger.error('Erro ao mover anexos %s: %s', src, e)


# ── Rotas existentes ────────────────────────────────────────────────────────

@app.route('/')
def index():
    return send_file('/var/www/iob-analistas/html/index.html')


@app.route('/api/responses')
def list_responses():
    try:
        files = sorted(
            [f for f in os.listdir(DATA_DIR) if f.endswith('.json')],
            reverse=True
        )
        return jsonify({'total': len(files), 'files': files}), 200
    except Exception as e:
        app.logger.error('Erro ao listar respostas: %s', e)
        return jsonify({'error': 'Erro interno'}), 500


@app.route('/api/response/<filename>')
def get_response(filename):
    if not VALID_FILENAME.match(filename):
        abort(400)
    filepath = os.path.join(DATA_DIR, filename)
    if not os.path.isfile(filepath):
        abort(404)
    try:
        with open(filepath, 'r', encoding='utf-8') as f:
            return jsonify(json.load(f)), 200
    except Exception as e:
        app.logger.error('Erro ao ler arquivo: %s', e)
        return jsonify({'error': 'Erro interno'}), 500


@app.route('/api/health')
def health():
    return jsonify({'status': 'ok'}), 200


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

        for _ in range(5):
            token = secrets.token_urlsafe(8).rstrip('=')
            dest = os.path.join(LINKS_DIR, token + '.json')
            if not os.path.exists(dest):
                break
        else:
            return jsonify({'error': 'Falha ao gerar token'}), 500

        payload = {
            'prazo':        prazo,
            'analista':     analista,
            'email':        email,
            'telefone':     telefone,
            'ticket':       ticket,
            'area':         area,
            'envio':        envio,
            'observacoes':  observacoes,
            'fornecedor':   fornecedor,
            'createdAt':    datetime.now(timezone.utc).isoformat(),
            'respostaFile': '',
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
    """Permite ao analista alterar o prazo e/ou observações do link já gerado."""
    if not VALID_TOKEN.match(token):
        return jsonify({'error': 'Token inválido'}), 400
    path = os.path.join(LINKS_DIR, token + '.json')
    if not os.path.isfile(path):
        return jsonify({'error': 'Link não encontrado'}), 404

    body = request.get_json(silent=True) or {}
    novo_prazo       = (body.get('prazo')       or '').strip()
    novo_observacoes = body.get('observacoes')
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


# ── Download de anexos pelo analista ────────────────────────────────────────
# O upload acontece no iob-api (porta 5000, domínio fornecedores). Aqui só
# servimos para que o analista baixe pelo próprio domínio (analistas.*) e evite
# problema de CORS/cookie em links abertos a partir da UI de análise.

# ── Histórico de avaliações ─────────────────────────────────────────────────
# Varre DATA_DIR, extrai metadados leves de cada JSON (ticket, data de envio,
# analista responsável, parecer) e devolve lista ordenada por data desc.

def _extrair_meta_avaliacao(path):
    """Lê um JSON de resposta e devolve apenas os metadados exibidos no histórico.
    Prioriza _meta.contato_iob (injetado no /api/submit com base no token do link);
    cai no respostas.campos como fallback para avaliações legadas."""
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except Exception:
        return None

    meta     = data.get('_meta') or {}
    contato  = meta.get('contato_iob') or {}
    campos   = (data.get('respostas') or {}).get('campos') or {}
    parecer  = data.get('parecer') or {}

    return {
        'filename':     os.path.basename(path),
        'submissao_id': meta.get('submissao_id') or data.get('submissao_id') or '',
        'submissao_token': meta.get('submissao_token') or '',
        'enviado_em':   meta.get('received_at') or meta.get('exportadoEm') or '',
        'ticket':       contato.get('ticket')     or campos.get('ticket.numero') or '',
        'area':         contato.get('area')       or campos.get('ticket.area')   or '',
        'fornecedor':   contato.get('fornecedor') or '',
        'analista':     contato.get('analista')   or campos.get('analista.nome')  or '',
        'analista_email': contato.get('email')    or campos.get('analista.email') or '',
        'analista_tel':   contato.get('telefone') or campos.get('analista.tel')   or '',
        'prazo_resposta': contato.get('prazo')    or campos.get('prazo.resposta') or '',
        'envio':          contato.get('envio')    or campos.get('prazo.envio')    or '',
        'observacoes':    contato.get('observacoes') or campos.get('observacoes') or '',
        'parecer_decisao':      parecer.get('decisao') or '',
        'parecer_justificativa':parecer.get('justificativa') or '',
        'concluida_em':         parecer.get('concluidaEm') or '',
        'concluida_por':        parecer.get('concluidaPor') or '',
    }


def _item_do_link(token, link_data):
    """Transforma /links/<token>.json em uma entrada do histórico."""
    return {
        'token':          token,
        'filename':       link_data.get('respostaFile') or '',
        'submissao_id':   '',
        'submissao_token': token,
        'ticket':         link_data.get('ticket')     or '',
        'area':           link_data.get('area')       or '',
        'fornecedor':     link_data.get('fornecedor') or '',
        'analista':       link_data.get('analista')   or '',
        'analista_email': link_data.get('email')      or '',
        'analista_tel':   link_data.get('telefone')   or '',
        'prazo_resposta': link_data.get('prazo')      or '',
        'envio':          link_data.get('envio')      or '',
        'observacoes':    link_data.get('observacoes') or '',
        'enviado_em':     link_data.get('recebidaEm') or '',
        'criado_em':      link_data.get('createdAt')  or '',
        'parecer_decisao': '',
        'parecer_justificativa': '',
        'concluida_em': '',
        'concluida_por': '',
    }


# ── Parecer do analista ─────────────────────────────────────────────────────
# Espelha o endpoint do iob-api (porta 5000). O navegador do analista chama
# esse path no próprio domínio (analistas.iob.com.br), que roteia para este
# service. Sem o espelho, o botão "Finalizar análise" retornava HTTP 404.

VALID_RESPONSE_FILENAME = re.compile(r'^[\w\-]+\.json$')

@app.route('/api/parecer/<filename>', methods=['POST'])
def analista_salvar_parecer(filename):
    if not VALID_RESPONSE_FILENAME.match(filename):
        return jsonify({'error': 'Nome inválido'}), 400
    body = request.get_json(silent=True) or {}
    decisao        = (body.get('decisao') or '').strip()
    justificativa  = (body.get('justificativa') or '').strip()
    atualizado_por = (body.get('atualizadoPor') or '').strip() or '(desconhecido)'
    finalizar      = body.get('finalizar', None)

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
        # Persiste timeline de ações do analista (abriu/salvou/finalizou/reabriu/devolveu).
        # Esses eventos alimentam o painel "Histórico de ações" no card do parecer.
        acoes = data.get('acoes') or []
        acoes.append({
            'quando':   agora_iso,
            'por':      atualizado_por,
            'acao':     acao,
            'decisao':  decisao or '',
        })
        # Cap defensivo (150 eventos por avaliação é mais que suficiente para auditoria)
        data['acoes'] = acoes[-150:]
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        app.logger.info('Parecer salvo em %s: %s (finalizar=%s, acao=%s, por=%s)',
                        filename, decisao or '(em branco)', finalizar, acao, atualizado_por)
        return jsonify({'status': 'ok', 'acao': acao, 'quando': agora_iso}), 200
    except Exception as e:
        app.logger.error('Erro ao salvar parecer em %s: %s', filename, e)
        return jsonify({'error': 'Erro interno'}), 500


@app.route('/api/acoes/<filename>', methods=['GET'])
def analista_listar_acoes(filename):
    """Devolve a timeline de ações registradas na avaliação (abriu, salvou,
    finalizou, reabriu, devolveu). Alimenta o painel "Histórico de ações"
    no card do parecer. Retorna lista vazia quando não há eventos."""
    if not VALID_RESPONSE_FILENAME.match(filename):
        return jsonify({'error': 'Nome inválido'}), 400
    path = os.path.join(DATA_DIR, filename)
    if not os.path.isfile(path):
        return jsonify({'error': 'Arquivo não encontrado'}), 404
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        acoes = data.get('acoes') or []
        return jsonify({'total': len(acoes), 'acoes': acoes}), 200
    except Exception as e:
        app.logger.error('Erro ao ler ações de %s: %s', filename, e)
        return jsonify({'error': 'Erro interno'}), 500


@app.route('/api/acoes/<filename>', methods=['POST'])
def analista_registrar_acao(filename):
    """Registra uma ação avulsa do analista (ex.: 'abriu_avaliacao',
    'exportou_pdf'). Chamado pelo front após carregar uma avaliação do servidor."""
    if not VALID_RESPONSE_FILENAME.match(filename):
        return jsonify({'error': 'Nome inválido'}), 400
    body = request.get_json(silent=True) or {}
    acao = (body.get('acao') or '').strip()
    por  = (body.get('por') or '').strip() or '(desconhecido)'
    detalhes = (body.get('detalhes') or '').strip()
    if not acao or len(acao) > 50:
        return jsonify({'error': 'Ação inválida'}), 400
    if len(detalhes) > 500:
        return jsonify({'error': 'Detalhes muito longos'}), 400
    path = os.path.join(DATA_DIR, filename)
    if not os.path.isfile(path):
        return jsonify({'error': 'Arquivo não encontrado'}), 404
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        acoes = data.get('acoes') or []
        acoes.append({
            'quando':   datetime.now(timezone.utc).isoformat(),
            'por':      por,
            'acao':     acao,
            'detalhes': detalhes,
        })
        data['acoes'] = acoes[-150:]
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        app.logger.info('Ação registrada em %s: %s (por %s)', filename, acao, por)
        return jsonify({'status': 'ok'}), 200
    except Exception as e:
        app.logger.error('Erro ao registrar ação em %s: %s', filename, e)
        return jsonify({'error': 'Erro interno'}), 500


@app.route('/api/historico', methods=['GET'])
def listar_historico():
    """Histórico unificado: todos os links já gerados + merge com as respostas.
    Status possíveis:
      aguardando → link gerado, fornecedor ainda não enviou
      recebida   → fornecedor enviou, analista ainda não emitiu parecer
      concluida  → analista emitiu parecer (recomendada / ressalvas / não recomendada)
    """
    try:
        itens = []
        tokens_vistos    = set()
        filenames_vistos = set()   # v3.8 — dedup extra por filename

        # 1) Varre todos os links já gerados
        if os.path.isdir(LINKS_DIR):
            for arq in sorted(os.listdir(LINKS_DIR), reverse=True):
                if not arq.endswith('.json'):
                    continue
                token = arq[:-5]
                try:
                    with open(os.path.join(LINKS_DIR, arq), 'r', encoding='utf-8') as f:
                        link_data = json.load(f)
                except Exception:
                    continue

                item = _item_do_link(token, link_data)
                resposta_file = link_data.get('respostaFile') or ''

                # Se o fornecedor já respondeu, enriquece com os dados do JSON de resposta
                if resposta_file:
                    resp_path = os.path.join(DATA_DIR, resposta_file)
                    if os.path.isfile(resp_path):
                        meta_resposta = _extrair_meta_avaliacao(resp_path)
                        if meta_resposta:
                            # dados da resposta prevalecem sobre dados do link
                            for k, v in meta_resposta.items():
                                if v:
                                    item[k] = v
                            item['filename'] = resposta_file
                    filenames_vistos.add(resposta_file)

                # Define status: concluída só quando o analista clicou em Finalizar.
                if item.get('concluida_em'):
                    item['status'] = 'concluida'
                elif item.get('enviado_em'):
                    item['status'] = 'recebida'
                else:
                    item['status'] = 'aguardando'

                itens.append(item)
                tokens_vistos.add(token)

        # 2) Varre arquivos de resposta que não tenham token vinculado
        #    (fluxos legados ou envios sem link)
        # v3.8 — dedup por filename TAMBÉM, para cobrir o caso em que o link
        # existe e aponta para o arquivo mas o _meta.submissao_token da resposta
        # não foi gravado. Sem isso o histórico mostrava 2 cards para o mesmo envio.
        if os.path.isdir(DATA_DIR):
            for arq in sorted(os.listdir(DATA_DIR), reverse=True):
                if not arq.endswith('.json'):
                    continue
                if arq in filenames_vistos:
                    continue  # resposta já contabilizada via link no laço 1
                path = os.path.join(DATA_DIR, arq)
                meta = _extrair_meta_avaliacao(path)
                if not meta:
                    continue
                token = meta.get('submissao_token') or ''
                if token and token in tokens_vistos:
                    continue  # já processado no laço anterior
                meta['token']  = token
                meta['status'] = 'concluida' if meta.get('parecer_decisao') else 'recebida'
                itens.append(meta)

        # Ordena por data mais recente (envio > criação)
        def _chave(i):
            return i.get('enviado_em') or i.get('criado_em') or ''
        itens.sort(key=_chave, reverse=True)

        return jsonify({'total': len(itens), 'itens': itens}), 200
    except Exception as e:
        app.logger.error('Erro ao montar histórico: %s', e)
        return jsonify({'error': 'Erro interno'}), 500


# ── v3.6 — Exclusão de avaliação + log consolidado ──────────────────────────

def _append_log_exclusao(evento):
    """Append-only de uma exclusão no arquivo exclusoes.jsonl (uma linha JSON por exclusão).
    Nunca sobrescreve; nunca lê o conteúdo apagado (preserva confidencialidade)."""
    try:
        os.makedirs(LOGS_DIR, exist_ok=True)
        with open(EXCLUSOES_LOG, 'a', encoding='utf-8') as f:
            f.write(json.dumps(evento, ensure_ascii=False) + '\n')
    except Exception as e:
        app.logger.error('Erro ao gravar log de exclusão: %s', e)


@app.route('/api/avaliacao/<token>', methods=['DELETE'])
def excluir_avaliacao(token):
    """Exclui uma avaliação completa: link + resposta + anexos + devolução pendente.
    Exige e-mail de quem executou e motivo da exclusão. Registra no log append-only.

    Body JSON: { email: str, motivo: str }
    Resposta: 200 { status, removidos: {link, resposta, anexos, devolucao} }
    """
    if not VALID_TOKEN.match(token):
        return jsonify({'error': 'Token inválido'}), 400

    body = request.get_json(silent=True) or {}
    email  = (body.get('email')  or '').strip()
    motivo = (body.get('motivo') or '').strip()

    if not email or not EMAIL_RE.match(email):
        return jsonify({'error': 'E-mail do responsável é obrigatório'}), 400
    if not motivo or len(motivo) < 5:
        return jsonify({'error': 'Motivo é obrigatório (mínimo 5 caracteres)'}), 400
    if len(motivo) > 1000:
        return jsonify({'error': 'Motivo muito longo (máximo 1000 caracteres)'}), 400

    link_path = os.path.join(LINKS_DIR, token + '.json')
    link_existe = os.path.isfile(link_path)
    link_data = None
    filename = ''
    fornecedor = ''
    ticket = ''

    if link_existe:
        # Lê o link para capturar metadados (fornecedor, ticket, filename, sub_id) antes de apagar
        try:
            with open(link_path, 'r', encoding='utf-8') as f:
                link_data = json.load(f)
        except Exception as e:
            app.logger.error('Erro ao ler link %s pra exclusão: %s', token, e)
            return jsonify({'error': 'Erro interno ao ler o link'}), 500
        filename   = link_data.get('respostaFile') or ''
        fornecedor = link_data.get('fornecedor')   or ''
        ticket     = link_data.get('ticket')       or ''
    else:
        # v3.8 — Fallback para resposta ÓRFÃ: o link já não existe, mas pode haver
        # um JSON em DATA_DIR com _meta.submissao_token igual ao token. Sem esse
        # fallback o analista via o card no histórico mas o DELETE respondia 404
        # ("Avaliação não encontrada") e a resposta ficava impossível de remover.
        if os.path.isdir(DATA_DIR):
            for arq in os.listdir(DATA_DIR):
                if not arq.endswith('.json'):
                    continue
                path_arq = os.path.join(DATA_DIR, arq)
                try:
                    with open(path_arq, 'r', encoding='utf-8') as f:
                        d = json.load(f)
                except Exception:
                    continue
                meta_arq = d.get('_meta') or {}
                tok_arq  = (meta_arq.get('submissao_token') or '').strip()
                if tok_arq == token:
                    contato = meta_arq.get('contato_iob') or {}
                    filename   = arq
                    fornecedor = contato.get('fornecedor') or ''
                    ticket     = contato.get('ticket')     or ''
                    link_data  = {'respostaFile': arq}  # marca que há algo a apagar
                    app.logger.info('Exclusão em modo órfão: link ausente, resposta encontrada em %s (token=%s)', arq, token)
                    break
        if not link_data:
            return jsonify({'error': 'Avaliação não encontrada'}), 404

    sub_id = None
    removidos = {'link': False, 'resposta': False, 'anexos': False, 'devolucao': False}

    # 1. Apaga o JSON de resposta, se existir
    if filename and VALID_RESPONSE_FILENAME.match(filename):
        resp_path = os.path.join(DATA_DIR, filename)
        if os.path.isfile(resp_path):
            sub_id = _sub_id_do_json(resp_path)
            try:
                os.remove(resp_path)
                removidos['resposta'] = True
            except Exception as e:
                app.logger.error('Erro ao remover resposta %s: %s', filename, e)

    # 2. Apaga a pasta de anexos (ATTACH_DIR/<sub_id>), se houver
    if sub_id and VALID_SUBMISSAO.match(sub_id):
        pasta_anexos = os.path.join(ATTACH_DIR, sub_id)
        if os.path.isdir(pasta_anexos):
            try:
                shutil.rmtree(pasta_anexos)
                removidos['anexos'] = True
            except Exception as e:
                app.logger.error('Erro ao remover anexos %s: %s', pasta_anexos, e)

    # 3. Apaga devolução pendente, se houver
    if sub_id and VALID_SUBMISSAO.match(sub_id):
        devol_path = os.path.join(DEVOLUCAO_DIR, sub_id + '.json')
        if os.path.isfile(devol_path):
            try:
                os.remove(devol_path)
                removidos['devolucao'] = True
            except Exception as e:
                app.logger.error('Erro ao remover devolução %s: %s', sub_id, e)

    # 4. Por último, apaga o próprio link (depois de tudo pra ter os metadados)
    if link_existe:
        try:
            os.remove(link_path)
            removidos['link'] = True
        except Exception as e:
            app.logger.error('Erro ao remover link %s: %s', token, e)
            return jsonify({'error': 'Erro interno ao remover link'}), 500

    # 5. Registra no log append-only — tudo o que sobrou dos metadados vai pra cá.
    evento = {
        'quando':      datetime.now(timezone.utc).isoformat(),
        'acao':        'excluiu_avaliacao',
        'por':         email,     # e-mail do responsável pela exclusão
        'motivo':      motivo,
        'token':       token,
        'filename':    filename,
        'submissao_id': sub_id or '',
        'fornecedor':  fornecedor,
        'ticket':      ticket,
        'removidos':   removidos,
    }
    _append_log_exclusao(evento)
    app.logger.info('AVALIAÇÃO EXCLUÍDA: token=%s por %s motivo="%s" removidos=%s',
                    token, email, motivo[:60], removidos)

    return jsonify({'status': 'ok', 'removidos': removidos}), 200


@app.route('/api/logs', methods=['GET'])
def listar_logs():
    """Log consolidado: agrega eventos de todos os JSONs em DATA_DIR (data['acoes'])
    + o log de exclusões (que fica num arquivo separado porque a avaliação foi
    apagada e não existe mais JSON pra ler).

    Query params:
      ?desde=YYYY-MM-DD  ?ate=YYYY-MM-DD  ?tipo=<acao>  ?q=<texto>  ?limit=<N>

    Retorna sempre ordenado do mais novo pro mais antigo.
    """
    desde = (request.args.get('desde') or '').strip()
    ate   = (request.args.get('ate')   or '').strip()
    tipo  = (request.args.get('tipo')  or '').strip().lower()
    q     = (request.args.get('q')     or '').strip().lower()
    try:
        limit = int(request.args.get('limit') or '500')
    except (TypeError, ValueError):
        limit = 500
    limit = max(1, min(limit, 5000))

    if desde and not re.match(r'^\d{4}-\d{2}-\d{2}$', desde):
        return jsonify({'error': 'Parâmetro "desde" inválido (use YYYY-MM-DD)'}), 400
    if ate and not re.match(r'^\d{4}-\d{2}-\d{2}$', ate):
        return jsonify({'error': 'Parâmetro "ate" inválido (use YYYY-MM-DD)'}), 400

    eventos = []

    # 1. Agrega ações de todas as avaliações em DATA_DIR (abriu/salvou/finalizou/reabriu/devolveu/exportou)
    try:
        if os.path.isdir(DATA_DIR):
            for arq in os.listdir(DATA_DIR):
                if not arq.endswith('.json'):
                    continue
                path = os.path.join(DATA_DIR, arq)
                try:
                    with open(path, 'r', encoding='utf-8') as f:
                        data = json.load(f)
                except Exception:
                    continue
                meta    = data.get('_meta') or {}
                contato = meta.get('contato_iob') or {}
                fornecedor = contato.get('fornecedor') or ''
                ticket     = contato.get('ticket')     or ''
                token      = meta.get('submissao_token') or ''
                for a in (data.get('acoes') or []):
                    eventos.append({
                        'quando':     a.get('quando') or '',
                        'acao':       a.get('acao')   or '',
                        'por':        a.get('por')    or '',
                        'detalhes':   a.get('detalhes') or a.get('decisao') or '',
                        'filename':   arq,
                        'token':      token,
                        'fornecedor': fornecedor,
                        'ticket':     ticket,
                    })
    except Exception as e:
        app.logger.error('Erro ao ler ações para /api/logs: %s', e)

    # 2. Agrega o log de exclusões (arquivo append-only, uma linha por exclusão)
    try:
        if os.path.isfile(EXCLUSOES_LOG):
            with open(EXCLUSOES_LOG, 'r', encoding='utf-8') as f:
                for linha in f:
                    linha = linha.strip()
                    if not linha:
                        continue
                    try:
                        ev = json.loads(linha)
                    except Exception:
                        continue
                    eventos.append({
                        'quando':     ev.get('quando') or '',
                        'acao':       ev.get('acao')   or 'excluiu_avaliacao',
                        'por':        ev.get('por')    or '',
                        'detalhes':   ev.get('motivo') or '',
                        'filename':   ev.get('filename') or '',
                        'token':      ev.get('token')  or '',
                        'fornecedor': ev.get('fornecedor') or '',
                        'ticket':     ev.get('ticket') or '',
                    })
    except Exception as e:
        app.logger.error('Erro ao ler %s: %s', EXCLUSOES_LOG, e)

    # 3. Filtros
    def _ok(ev):
        if desde and ev.get('quando', '')[:10] < desde:
            return False
        if ate and ev.get('quando', '')[:10] > ate:
            return False
        if tipo and ev.get('acao', '').lower() != tipo:
            return False
        if q:
            blob = ' '.join([
                ev.get('fornecedor', ''), ev.get('ticket', ''),
                ev.get('por', ''), ev.get('detalhes', ''),
                ev.get('acao', ''),
            ]).lower()
            if q not in blob:
                return False
        return True

    eventos = [e for e in eventos if _ok(e)]
    eventos.sort(key=lambda e: e.get('quando', ''), reverse=True)
    eventos = eventos[:limit]

    return jsonify({'total': len(eventos), 'eventos': eventos}), 200


MAX_DEVOLUCAO_BYTES_ANALISTA = 2 * 1024 * 1024  # 2 MB

@app.route('/api/devolvida/<sub_id>', methods=['GET'])
def analista_ler_devolucao(sub_id):
    """Consulta se existe uma devolução pendente para este submissao_id."""
    if not VALID_SUBMISSAO.match(sub_id):
        return jsonify({'error': 'ID inválido'}), 400
    path = os.path.join(DEVOLUCAO_DIR, sub_id + '.json')
    if not os.path.isfile(path):
        return jsonify({'status': 'none'}), 404
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return jsonify(json.load(f)), 200
    except Exception as e:
        app.logger.error('Erro ao ler devolução %s: %s', sub_id, e)
        return jsonify({'error': 'Erro interno'}), 500


@app.route('/api/devolvida/<sub_id>', methods=['POST'])
def analista_gravar_devolucao(sub_id):
    """Grava uma devolução para correção, acionada pelo botão
    Devolver para correção no painel do analista (analistas.iob.com.br)."""
    if not VALID_SUBMISSAO.match(sub_id):
        return jsonify({'error': 'ID de submissão inválido'}), 400
    if request.content_length and request.content_length > MAX_DEVOLUCAO_BYTES_ANALISTA:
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
        app.logger.info('Devolução gravada (analista): %s (%d comentários)', sub_id, len(comentarios))
        return jsonify({'status': 'ok'}), 201
    except Exception as e:
        app.logger.error('Erro ao gravar devolução %s: %s', sub_id, e)
        return jsonify({'error': 'Erro interno'}), 500


@app.route('/api/devolvida/<sub_id>', methods=['DELETE'])
def analista_apagar_devolucao(sub_id):
    """Permite ao analista cancelar a devolução pendente."""
    if not VALID_SUBMISSAO.match(sub_id):
        return jsonify({'error': 'ID de submissão inválido'}), 400
    path = os.path.join(DEVOLUCAO_DIR, sub_id + '.json')
    if not os.path.isfile(path):
        return jsonify({'status': 'ok'}), 200
    try:
        os.remove(path)
        app.logger.info('Devolução removida (analista): %s', sub_id)
        return jsonify({'status': 'ok'}), 200
    except Exception as e:
        app.logger.error('Erro ao remover devolução %s: %s', sub_id, e)
        return jsonify({'error': 'Erro interno'}), 500


@app.route('/api/attachment/<sub_id>/<atch_id>')
@app.route('/api/attachment/<sub_id>/<atch_id>/<path:_nome>')
def analista_download_attachment(sub_id, atch_id, _nome=None):
    if not VALID_SUBMISSAO.match(sub_id) or not VALID_ATTACH_ID.match(atch_id):
        abort(400)
    pasta = os.path.join(ATTACH_DIR, sub_id)
    if not os.path.isdir(pasta):
        abort(404)
    prefixo = atch_id + '__'
    caminho = None
    for arq in os.listdir(pasta):
        if arq.startswith(prefixo):
            caminho = os.path.join(pasta, arq)
            break
    if not caminho:
        abort(404)
    _, ext = os.path.splitext(caminho)
    ext = ext.lower().lstrip('.')
    mime = MIME_POR_EXT.get(ext) or mimetypes.guess_type(caminho)[0] or 'application/octet-stream'
    nome_download = os.path.basename(caminho).split('__', 1)[-1]
    resp = send_file(caminho, mimetype=mime, as_attachment=False, download_name=nome_download)
    resp.headers['Content-Disposition']    = 'inline; filename="' + nome_download + '"'
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    resp.headers['Cache-Control']          = 'private, no-store'
    return resp


# ── Arquivo Morto ────────────────────────────────────────────────────────────

@app.route('/api/archive', methods=['POST'])
def archive_files():
    """Move um ou mais JSONs de DATA_DIR para ARCHIVE_DIR e registra a data."""
    body = request.get_json(silent=True) or {}
    files = body.get('files', [])

    if not files or not isinstance(files, list):
        return jsonify({'error': 'Campo "files" obrigatório (lista)'}), 400

    os.makedirs(ARCHIVE_DIR, exist_ok=True)
    manifest = _read_manifest()
    moved, errors = [], []

    for filename in files:
        if not VALID_FILENAME.match(str(filename)):
            errors.append({'file': filename, 'error': 'nome inválido'})
            continue

        src = os.path.join(DATA_DIR, filename)
        dst = os.path.join(ARCHIVE_DIR, filename)

        if not os.path.isfile(src):
            errors.append({'file': filename, 'error': 'arquivo não encontrado'})
            continue

        try:
            # Antes de mover o JSON, descobre o submissao_id dele para mover a pasta de anexos junto
            sub_id = _sub_id_do_json(src)

            # Se já existe no arquivo morto, renomeia para não sobrescrever
            if os.path.isfile(dst):
                ts = datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')
                dst = os.path.join(ARCHIVE_DIR, f'{ts}_{filename}')

            shutil.move(src, dst)
            archive_name = os.path.basename(dst)
            manifest[archive_name] = datetime.now(timezone.utc).isoformat()
            moved.append(archive_name)
            app.logger.info('Arquivado: %s → %s', src, dst)

            # Move os anexos associados (silencioso se a submissão não tiver anexos)
            _mover_pasta_anexos(sub_id, ATTACH_DIR, ATTACH_ARCHIVE_DIR)
        except Exception as e:
            app.logger.error('Erro ao arquivar %s: %s', filename, e)
            errors.append({'file': filename, 'error': str(e)})

    _write_manifest(manifest)
    return jsonify({'moved': moved, 'errors': errors}), 200


@app.route('/api/restore', methods=['POST'])
def restore_files():
    """Move arquivos do ARCHIVE_DIR de volta para DATA_DIR."""
    body = request.get_json(silent=True) or {}
    files = body.get('files', [])

    if not files or not isinstance(files, list):
        return jsonify({'error': 'Campo "files" obrigatório (lista)'}), 400

    manifest = _read_manifest()
    restored, errors = [], []

    for filename in files:
        if not VALID_FILENAME.match(str(filename)):
            errors.append({'file': filename, 'error': 'nome inválido'})
            continue

        src = os.path.join(ARCHIVE_DIR, filename)
        dst = os.path.join(DATA_DIR, filename)

        if not os.path.isfile(src):
            errors.append({'file': filename, 'error': 'arquivo não encontrado no arquivo morto'})
            continue

        try:
            sub_id = _sub_id_do_json(src)

            if os.path.isfile(dst):
                ts = datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')
                dst = os.path.join(DATA_DIR, f'{ts}_{filename}')

            shutil.move(src, dst)
            manifest.pop(filename, None)
            restored.append(os.path.basename(dst))
            app.logger.info('Restaurado: %s → %s', src, dst)

            # Restaura os anexos junto
            _mover_pasta_anexos(sub_id, ATTACH_ARCHIVE_DIR, ATTACH_DIR)
        except Exception as e:
            app.logger.error('Erro ao restaurar %s: %s', filename, e)
            errors.append({'file': filename, 'error': str(e)})

    _write_manifest(manifest)
    return jsonify({'restored': restored, 'errors': errors}), 200


@app.route('/api/archived')
def list_archived():
    """Lista os arquivos no arquivo morto com a data de arquivamento."""
    try:
        os.makedirs(ARCHIVE_DIR, exist_ok=True)
        manifest = _read_manifest()
        files = []
        for f in sorted(os.listdir(ARCHIVE_DIR), reverse=True):
            if not f.endswith('.json'):
                continue
            files.append({
                'file':        f,
                'archivedAt':  manifest.get(f),
            })
        return jsonify({'total': len(files), 'files': files}), 200
    except Exception as e:
        app.logger.error('Erro ao listar arquivo morto: %s', e)
        return jsonify({'error': 'Erro interno'}), 500
