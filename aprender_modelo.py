# -*- coding: utf-8 -*-
# aprender_modelo.py v3 (12/11/2026)
# v3: ajuste de patamar (quebra estrutural, ex.: GRU3 apos fechamento do GRU2),
#     projecao de iFood (por loja) e Keeta (rede) por dia da semana em projecoes_delivery,
#     e fechamento do mes por loja (salao + iFood + Keeta) no fim da rodada
# v2 (09/11/2026):
# - Tambore entra no modelo (TAM / Olive Garden - Tambore -> 'Tambore')
# - Calibracao automatica: a cada rodada, backtest de 12 semanas por filial escolhe o metodo de menor erro
#   e corrige o vies pelo erro das ultimas 8 semanas
# - Loja sem venda de salao nos ultimos 14 dias nao recebe projecao (ex.: GRU2 zerada)
# - Feriado so recebe fator de evento em dia util (seg-sex); feriado em sab/dom fica com fator 1
import warnings, unicodedata; warnings.filterwarnings("ignore")
import pandas as pd, numpy as np
from datetime import timedelta
from db import get_conn

METODOS = ['atual', 'atual_calib', 'dow8_saz', 'dow8_saz_calib', 'mix']
FILIAIS_TODAS = ['Aricanduva', 'Center Norte', 'Dom Pedro', 'Guarulhos GRU2', 'Guarulhos GRU3', 'Morumbi', 'Tambore']
JANELA_CALIB = 56      # dias de erro usados para corrigir o vies
CLIP_CALIB = (0.7, 1.3)
SEMANAS_BT = 12        # semanas de backtest para escolher o metodo
MIN_N_ESCOLHA = 100    # com menos amostras, usa atual_calib
JANELA_NIVEL = 14      # dias usados para detectar mudanca de patamar
LIMIAR_NIVEL = 0.12    # so ajusta o patamar se o erro recente passar de 12%
CLIP_NIVEL = (0.75, 1.35)

def nome(f):
    f = str(f).replace('Olive Garden - ', '')
    return 'Tambore' if f in ('TAM', 'Tambore', 'Tambor\u00e9') else f

def sem_mes(d):
    return 1 if d.day <= 7 else 2 if d.day <= 14 else 3 if d.day <= 21 else 4

def params_atual(tr, origem):
    m = tr['venda_salao'].mean()
    fd = tr.groupby(tr['data'].dt.dayofweek)['venda_salao'].mean() / m
    fm = tr.groupby(tr['data'].dt.month)['venda_salao'].mean() / m
    fs = tr.groupby(tr['data'].map(sem_mes))['venda_salao'].mean() / m
    rec = tr[tr['data'] > origem - timedelta(days=28)]['venda_salao']
    fr = float(np.clip(rec.mean() / m if len(rec) else 1.0, 0.85, 1.15))
    f_a1 = (tr['venda_salao'] / tr['venda_ano1']).replace([np.inf, -np.inf], np.nan).dropna().median()
    return {'media': m, 'fd': fd, 'fm': fm, 'fs': fs, 'fr': fr, 'f_a1': f_a1}

def prev_atual(p, alvo, tudo_map):
    v = p['media'] * p['fd'].get(alvo.dayofweek, 1.0) * p['fm'].get(alvo.month, 1.0) * p['fr'] * p['fs'].get(sem_mes(alvo), 1.0)
    a1 = tudo_map.get(alvo - timedelta(days=364))
    if a1 and a1 > 0 and pd.notna(p['f_a1']):
        v = 0.7 * v + 0.3 * a1 * p['f_a1']
    return float(v)

def nivel_dow(serie, alvo, origem, k=8, desloc=0):
    o = origem - timedelta(days=desloc)
    s = serie[(serie['data'] > o - timedelta(days=7 * k)) & (serie['data'] <= o) & (serie['data'].dt.dayofweek == alvo.dayofweek)]['venda_salao']
    return float(s.median()) if len(s) else None

def prever(tr, serie_toda, tudo_map, origem, alvo, p, calib):
    pa = prev_atual(p, alvo, tudo_map)
    d8 = nivel_dow(tr, alvo, origem) or pa
    a1 = tudo_map.get(alvo - timedelta(days=364))
    base_a1 = nivel_dow(serie_toda, alvo, origem, desloc=364)
    saz = float(np.clip(a1 / base_a1, 0.7, 1.5)) if a1 and base_a1 and a1 > 0 and base_a1 > 0 else 1.0
    ds = d8 * saz
    return {'atual': pa, 'atual_calib': pa * calib['atual'], 'dow8_saz': ds,
            'dow8_saz_calib': ds * calib['dow8_saz'], 'mix': (d8 + ds * calib['dow8_saz']) / 2}

def calib_de(hist, origem):
    out = {}
    for m in ('atual', 'dow8_saz'):
        h = [r / p for a, p, r in hist[m] if origem - timedelta(days=JANELA_CALIB) < a <= origem and p > 0]
        out[m] = float(np.clip(np.median(h), *CLIP_CALIB)) if len(h) >= 10 else 1.0
    return out

print('=== SISTEMA DE APRENDIZADO CONTINUO (v3) ===\n')
conn = get_conn()
cur = conn.cursor()
vd = pd.read_sql('SELECT data, filial, venda_salao, venda_ano1 FROM vendas_diarias', conn)
ev = pd.read_sql('SELECT filial, data_inicio, data_fim, tipo, impacto_estimado_pct FROM calendario_eventos', conn)
vd['data'] = pd.to_datetime(vd['data'])
vd['fil'] = vd['filial'].map(nome)
df = vd.groupby(['fil', 'data'], as_index=False)[['venda_salao', 'venda_ano1']].sum(min_count=1)
df['venda_salao'] = df['venda_salao'].fillna(0).astype(float)
df['venda_ano1'] = df['venda_ano1'].astype(float)
hoje = df['data'].max()

# ETAPA 0 - padronizar Tambore no historico de projecoes
cur.execute("ALTER TABLE projecoes_historico ADD COLUMN IF NOT EXISTS metodo text")
cur.execute("ALTER TABLE projecoes_historico ADD COLUMN IF NOT EXISTS fator_calib double precision")
cur.execute("""UPDATE projecoes_historico p SET filial='Tambore'
               WHERE p.filial IN ('TAM','Olive Garden - Tambore')
                 AND NOT EXISTS (SELECT 1 FROM projecoes_historico q WHERE q.filial='Tambore'
                                 AND q.data_projecao=p.data_projecao AND q.data_alvo=p.data_alvo)""")
print(f'ETAPA 0 - {cur.rowcount} projecoes do Tambore renomeadas para "Tambore"')
cur.execute("SELECT COUNT(*) FROM projecoes_historico WHERE filial IN ('TAM','Olive Garden - Tambore')")
print(f'  sobraram {cur.fetchone()[0]} linhas com nome antigo (duplicadas de Tambore, ficam fora das contas)')
conn.commit()

# ETAPA 1 - erros das projecoes passadas
print('ETAPA 1 - Calculando erros de projecoes passadas...')
real_map_all = {(f, d.date()): v for f, d, v in zip(df['fil'], df['data'], df['venda_salao'])}
cur.execute('SELECT id, filial, data_alvo, valor_projetado FROM projecoes_historico WHERE valor_realizado IS NULL AND data_alvo <= %s', (hoje.date(),))
atualizados = 0
for pid, filial, data_alvo, proj in cur.fetchall():
    real = real_map_all.get((nome(filial), data_alvo))
    if real is None:
        continue
    proj = float(proj)
    erro_pct = (proj - real) / real * 100 if real > 0 else None
    cur.execute('UPDATE projecoes_historico SET valor_realizado=%s, erro_absoluto=%s, erro_pct=%s WHERE id=%s',
                (float(real), abs(proj - real), erro_pct, pid))
    atualizados += 1
conn.commit()
print(f'  {atualizados} projecoes atualizadas com valores realizados')

# eventos
eventos_por_filial, tipo_por_filial_data, semente_por_tipo = {}, {}, {}
for _, r in ev.iterrows():
    fs = [nome(r['filial'])] if pd.notna(r['filial']) and r['filial'] else FILIAIS_TODAS
    if r['tipo'] and pd.notna(r['impacto_estimado_pct']):
        semente_por_tipo[r['tipo']] = 1.0 + float(r['impacto_estimado_pct']) / 100.0
    d = pd.Timestamp(r['data_inicio'])
    while d <= pd.Timestamp(r['data_fim']):
        for f in fs:
            eventos_por_filial.setdefault(f, set()).add(d)
            if r['tipo']:
                tipo_por_filial_data[(f, d.date())] = r['tipo']
        d += timedelta(days=1)

hist_ev = pd.read_sql("""SELECT DISTINCT ON (filial, data_alvo) filial, data_alvo, valor_projetado_base, valor_realizado
                         FROM projecoes_historico WHERE valor_realizado IS NOT NULL AND valor_projetado_base > 0
                         ORDER BY filial, data_alvo, data_projecao DESC""", conn)
fator_por_tipo = {}
if len(hist_ev):
    hist_ev['data_alvo'] = pd.to_datetime(hist_ev['data_alvo'])
    hist_ev['tipo'] = [tipo_por_filial_data.get((nome(f), d.date())) for f, d in zip(hist_ev['filial'], hist_ev['data_alvo'])]
    hist_ev['util'] = hist_ev['data_alvo'].dt.dayofweek < 5
    hist_ev['ratio'] = hist_ev['valor_realizado'] / hist_ev['valor_projetado_base']
    h = hist_ev.dropna(subset=['tipo'])
    h = h[(h['tipo'] != 'feriado') | h['util']]   # feriado aprendido so com feriados em dia util
    for tp, g in h.groupby('tipo'):
        if len(g) >= 6:
            fator_por_tipo[tp] = float(g['ratio'].median())
print('  Fatores de evento aprendidos:', {k: round(v, 3) for k, v in fator_por_tipo.items()})

def fator_evento(fil, alvo):
    tp = tipo_por_filial_data.get((fil, alvo.date()))
    if not tp:
        return 1.0, None
    if tp == 'feriado' and alvo.dayofweek >= 5:
        return 1.0, tp
    return fator_por_tipo.get(tp, semente_por_tipo.get(tp, 1.0)), tp

# ETAPA 2 - backtest, escolha do metodo e projecao dos proximos 28 dias
print('ETAPA 2 - Backtest de 12 semanas, escolha do metodo e projecao dos proximos 28 dias...')
origens = sorted([hoje - timedelta(days=28 + 7 * k) for k in range(SEMANAS_BT)])
resumo, bt_rows = [], []
inseridos = 0
for fil in sorted(df['fil'].unique()):
    serie = df[df['fil'] == fil].sort_values('data')
    excl = eventos_por_filial.get(fil, set())
    limpo = serie[(serie['venda_salao'] > 0) & (~serie['data'].isin(excl))]
    tudo_map = dict(zip(serie['data'], serie['venda_salao']))
    if limpo[limpo['data'] > hoje - timedelta(days=14)].empty:
        cur.execute('DELETE FROM projecoes_historico WHERE data_projecao=%s AND filial=%s', (hoje.date(), fil))
        print(f'  {fil}: sem venda de salao nos ultimos 14 dias -> sem projecao ({cur.rowcount} projecoes de hoje removidas)')
        continue
    if len(limpo) < 56:
        print(f'  {fil}: menos de 56 dias de historico -> sem projecao')
        continue
    # backtest
    real_map = dict(zip(limpo['data'], limpo['venda_salao']))
    hist = {'atual': [], 'dow8_saz': []}
    hist_all = {m: [] for m in METODOS}
    erros = {m: [] for m in METODOS}
    for origem in origens:
        tr = limpo[limpo['data'] <= origem]
        if len(tr) < 56 or tr[tr['data'] > origem - timedelta(days=14)].empty:
            continue
        p = params_atual(tr, origem)
        cal = calib_de(hist, origem)
        for d in range(1, 29):
            alvo = origem + timedelta(days=d)
            if alvo not in real_map:
                continue
            real = real_map[alvo]
            pr = prever(tr, serie, tudo_map, origem, alvo, p, cal)
            hist['atual'].append((alvo, pr['atual'], real))
            hist['dow8_saz'].append((alvo, pr['dow8_saz'], real))
            for m in METODOS:
                erros[m].append((pr[m] - real) / real * 100)
                hist_all[m].append((alvo, pr[m], real))
    stats = {m: (float(np.mean(np.abs(e))), float(np.mean(e)), len(e)) for m, e in erros.items() if e}
    n_bt = max((s[2] for s in stats.values()), default=0)
    if n_bt >= MIN_N_ESCOLHA:
        metodo = min(stats, key=lambda m: stats[m][0] + abs(stats[m][1]))  # erro diario + vies (o vies acumula no fechamento do mes)
    else:
        metodo = 'atual_calib'
    for m, (mape, vies, n) in stats.items():
        bt_rows.append((fil, 'bt_' + m, mape, n, mape, vies))
    # projecao a partir de hoje
    p = params_atual(limpo, hoje)
    cal = calib_de(hist, hoje)
    fc = cal['atual'] if metodo == 'atual_calib' else cal['dow8_saz'] if metodo in ('dow8_saz_calib', 'mix') else 1.0
    # ajuste de patamar: compara as ultimas 2 semanas reais com o que o modelo de HOJE (mesmos parametros
    # usados na projecao) daria para esses dias; se o modelo ja se adaptou, a razao volta para perto de 1
    rec = []
    for alvo_r in sorted(real_map):
        if hoje - timedelta(days=JANELA_NIVEL) < alvo_r <= hoje:
            pr_r = prever(limpo, serie, tudo_map, hoje, alvo_r, p, cal)[metodo]
            if pr_r > 0:
                rec.append(real_map[alvo_r] / pr_r)
    nivel = 1.0
    nv = float(np.median(rec)) if rec else 1.0
    if len(rec) >= 10:
        if abs(nv - 1) > LIMIAR_NIVEL:
            nivel = float(np.clip(nv, *CLIP_NIVEL))
    soma_nov = 0.0
    for d in range(1, 29):
        alvo = hoje + timedelta(days=d)
        base = max(prever(limpo, serie, tudo_map, hoje, alvo, p, cal)[metodo], 0.0) * nivel
        f_ev, tp = fator_evento(fil, alvo)
        valor = base * f_ev
        if alvo.month == hoje.month:
            soma_nov += valor
        cur.execute("""INSERT INTO projecoes_historico (data_projecao, filial, data_alvo, valor_projetado, valor_projetado_base,
                         fator_dow, fator_mes, fator_rec, peso_stl, peso_a1, metodo, fator_calib)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                       ON CONFLICT (data_projecao, filial, data_alvo) DO UPDATE SET
                         valor_projetado=EXCLUDED.valor_projetado, valor_projetado_base=EXCLUDED.valor_projetado_base,
                         fator_dow=EXCLUDED.fator_dow, fator_mes=EXCLUDED.fator_mes, fator_rec=EXCLUDED.fator_rec,
                         peso_stl=EXCLUDED.peso_stl, peso_a1=EXCLUDED.peso_a1, metodo=EXCLUDED.metodo, fator_calib=EXCLUDED.fator_calib""",
                    (hoje.date(), fil, alvo.date(), float(valor), float(base),
                     float(p['fd'].get(alvo.dayofweek, 1.0)), float(p['fm'].get(alvo.month, 1.0)), float(p['fr']),
                     None, None, metodo, float(fc * nivel)))
        inseridos += 1
    mape, vies, n = stats.get(metodo, (np.nan, np.nan, 0))
    resumo.append((fil, metodo, mape, vies, n, fc * nivel, soma_nov, nivel, nv))
conn.commit()
print(f'  {inseridos} projecoes gravadas (novas ou atualizadas) para os proximos 28 dias')
print(f"\n  {'filial':<16} {'metodo':<15} {'MAPE bt':>8} {'vies bt':>8} {'n':>4} {'calib':>6} {'real/mod 14d':>12} {'patamar':>8} {'proj resto do mes':>18}")
for fil, m, mape, vies, n, fc, s, nv, nb in resumo:
    print(f'  {fil:<16} {m:<15} {mape:7.1f}% {vies:+7.1f}% {n:4d} {fc:6.3f} {nb:12.3f} {nv:8.3f} {s:18,.0f}'.replace(',', '.'))

# ETAPA 3 - parametros
print('\nETAPA 3 - Gravando parametros do modelo...')
sql = """INSERT INTO modelo_parametros (filial, parametro, valor, amostras, mape_historico, bias_historico)
         VALUES (%s,%s,%s,%s,%s,%s)
         ON CONFLICT (filial, parametro) DO UPDATE SET valor=EXCLUDED.valor, amostras=EXCLUDED.amostras,
           mape_historico=EXCLUDED.mape_historico, bias_historico=EXCLUDED.bias_historico, atualizado_em=CURRENT_TIMESTAMP"""
for row in bt_rows:
    cur.execute(sql, row)
for fil, m, mape, vies, n, fc, s, nv, nb in resumo:
    cur.execute(sql, (fil, 'fator_calib', fc, n, mape, vies))
    cur.execute(sql, (fil, 'fator_patamar', nv, n, mape, vies))
cur.execute("""SELECT filial, AVG(ABS(erro_pct)), AVG(erro_pct), COUNT(*) FROM projecoes_historico
               WHERE valor_realizado IS NOT NULL AND erro_pct IS NOT NULL AND filial NOT IN ('TAM','Olive Garden - Tambore')
               GROUP BY filial ORDER BY filial""")
for fil, mape, vies, n in cur.fetchall():
    cur.execute(sql, (fil, 'mape_bias', float(mape), int(n), float(mape), float(vies)))
    print(f'  {fil}: MAPE historico={float(mape):.1f}% | vies={float(vies):+.1f}% | n={n}')
conn.commit()

# ETAPA 4 - delivery por dia da semana (iFood por loja, Keeta rede) -> projecoes_delivery
print('\nETAPA 4 - Projetando delivery (iFood por loja e Keeta rede) por dia da semana...')
cur.execute("""CREATE TABLE IF NOT EXISTS projecoes_delivery (
                 id SERIAL PRIMARY KEY, data_projecao DATE NOT NULL, canal VARCHAR(20) NOT NULL, filial VARCHAR(50) NOT NULL,
                 data_alvo DATE NOT NULL, valor_projetado DOUBLE PRECISION, fator_ritmo DOUBLE PRECISION,
                 criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP, UNIQUE (data_projecao, canal, filial, data_alvo))""")
def nome_ifood(f):
    k = unicodedata.normalize('NFKD', str(f)).encode('ascii', 'ignore').decode().upper()
    for chave, n in (('MORUMBI', 'Morumbi'), ('CENTER NORTE', 'Center Norte'), ('DOM PEDRO', 'Dom Pedro'), ('ARICANDUVA', 'Aricanduva'), ('TAMBOR', 'Tambore')):
        if chave in k:
            return n
    return None
ifd = pd.read_sql('SELECT data, filial, faturamento FROM ifood_diario', conn)
ifd['fil'] = ifd['filial'].map(nome_ifood)
ifd = ifd.dropna(subset=['fil']).groupby(['fil', 'data'], as_index=False)['faturamento'].sum().rename(columns={'faturamento': 'v'})
ifd['canal'] = 'ifood'
kt = pd.read_sql("SELECT data, vendas_itens AS v FROM keeta_diario WHERE filial='REDE'", conn)
kt['fil'] = 'REDE'; kt['canal'] = 'keeta'
dl = pd.concat([ifd, kt[['fil', 'data', 'v', 'canal']]])
dl['data'] = pd.to_datetime(dl['data']); dl['v'] = dl['v'].astype(float)
SQL_DL = """INSERT INTO projecoes_delivery (data_projecao, canal, filial, data_alvo, valor_projetado, fator_ritmo)
            VALUES (%s,%s,%s,%s,%s,%s)
            ON CONFLICT (data_projecao, canal, filial, data_alvo) DO UPDATE SET
              valor_projetado=EXCLUDED.valor_projetado, fator_ritmo=EXCLUDED.fator_ritmo"""
n_dl = 0
for (canal, fil), g in dl.groupby(['canal', 'fil']):
    fim_s = g['data'].max()
    jan = g[(g['data'] > fim_s - timedelta(days=56)) & (g['v'] > 0)]
    if len(jan) < 5:
        continue
    perfil = jan.groupby(jan['data'].dt.dayofweek)['v'].mean()
    base_geral = jan['v'].mean()
    pf = lambda d: float(perfil.get(d.dayofweek, base_geral))
    ult = jan[jan['data'] > fim_s - timedelta(days=14)]
    esp = sum(pf(d) for d in ult['data'])
    ritmo = float(np.clip(ult['v'].sum() / esp, 0.7, 1.5)) if esp > 0 else 1.0
    for d in range(1, 29):
        alvo = fim_s + timedelta(days=d)
        cur.execute(SQL_DL, (hoje.date(), canal, fil, alvo.date(), pf(alvo) * ritmo, ritmo))
        n_dl += 1
    print(f'  {canal:<6} {fil:<14} dados ate {fim_s.date()} | ritmo {ritmo:.3f}')
conn.commit()
print(f'  {n_dl} projecoes de delivery gravadas')

# FECHAMENTO DO MES (mesmo calculo do dash e do report)
ini_mes = hoje.replace(day=1); fim_mes = (ini_mes + pd.offsets.MonthEnd(0))
sal_real = df[(df['data'] >= ini_mes) & (df['data'] <= hoje)].groupby('fil')['venda_salao'].sum()
cur.execute('SELECT filial, SUM(valor_projetado) FROM projecoes_historico WHERE data_projecao=%s AND data_alvo > %s AND data_alvo <= %s GROUP BY filial',
            (hoje.date(), hoje.date(), fim_mes.date()))
sal_proj = {f: float(v) for f, v in cur.fetchall()}
dl_mes = dl[(dl['data'] >= ini_mes) & (dl['data'] <= fim_mes)]
dl_real = dl_mes.groupby(['canal', 'fil'])['v'].sum()
cur.execute("""SELECT canal, filial, SUM(valor_projetado) FROM projecoes_delivery
               WHERE data_projecao=%s AND data_alvo <= %s GROUP BY canal, filial""", (hoje.date(), fim_mes.date()))
dl_proj = {(c, f): float(v) for c, f, v in cur.fetchall()}
print(f'\n=== FECHAMENTO {ini_mes:%m/%Y} PELO MODELO (salao + iFood + Keeta) | dados ate {hoje:%d/%m} ===')
print(f"  {'filial':<16} {'salao real':>12} {'salao proj':>12} {'iFood real':>11} {'iFood proj':>11} {'total mes':>13}")
tot = 0.0
for fil in sorted(set(sal_real.index) | set(sal_proj)):
    sr, sp = float(sal_real.get(fil, 0)), sal_proj.get(fil, 0.0)
    ir, ip = float(dl_real.get(('ifood', fil), 0)), dl_proj.get(('ifood', fil), 0.0)
    t = sr + sp + ir + ip; tot += t
    if t > 0:
        print(f'  {fil:<16} {sr:12,.0f} {sp:12,.0f} {ir:11,.0f} {ip:11,.0f} {t:13,.0f}'.replace(',', '.'))
kr, kp = float(dl_real.get(('keeta', 'REDE'), 0)), dl_proj.get(('keeta', 'REDE'), 0.0)
tot += kr + kp
print(f"  {'Keeta (rede)':<16} {'':>12} {'':>12} {kr:11,.0f} {kp:11,.0f} {kr + kp:13,.0f}".replace(',', '.'))
print(f"  {'REDE':<16} {'':>12} {'':>12} {'':>11} {'':>11} {tot:13,.0f}".replace(',', '.'))

cur.close()
conn.close()
print('\nAprendizado concluido!')
