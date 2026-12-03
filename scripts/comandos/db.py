"""Comando `db`: as pastas da biblioteca e o banco SQL, num lugar só.

  plpython.py db                         situação: banco, pastas, playlists e problemas
  plpython.py db move songs1 songs -y    troca uma pasta (ou arquivo) de lugar ou de nome e
                                         acerta o banco, as M3Us e os atalhos
  plpython.py db fix -y                  acerta banco e M3Us depois de mudanças feitas por fora
  plpython.py db backup -y               guarda a identificação de cada música dentro do MP3
  plpython.py db create -y               recria o banco do zero com os MP3 e os CSVs, sem internet

Sem -y, só mostra o que faria. Nenhum MP3 é apagado; um banco substituído vai para sql/backup/.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import shutil
import sqlite3
import sys
import time
import urllib.request

from comandos._comum import (abrir_banco, ativar_verbose, caminho_do_banco, novo_parser, opcoes_bancos,
                             opcoes_pastas, opcoes_verbose, pastas_da_biblioteca, traduzir_ajuda)

NOME = "db"
APELIDOS = ("banco",)
RESUMO = "pastas e banco SQL: situação, trocar pasta de lugar (songs1 → songs), recriar o banco sem internet"
OPCOES = "[move ORIGEM DESTINO | fix | backup | create]  -y/--apply  -c/--csvfile  -s  -p"
EXEMPLOS = """\
  plpython.py db                          # banco, pastas, playlists e o que está errado
  plpython.py db move songs1 songs        # mostra o que muda ao renomear a pasta das músicas
  plpython.py db move songs1 songs -y     # renomeia e acerta banco, M3Us e atalhos
  plpython.py db move playlists m3u -y    # a pasta das M3Us passa a ser m3u/
  plpython.py db fix -y                   # você mexeu nas pastas por fora: acerta banco e M3Us
  plpython.py db backup -y                # guarda a identificação dentro de cada MP3
  plpython.py db create -c csvs -y        # recria o banco a partir dos MP3 e CSVs (sem internet)

Já renomeou a pasta por fora (no Explorer)? Rode o mesmo `db move ORIGEM DESTINO -y`:
ele percebe que a pasta já mudou e só acerta o banco, as M3Us e os atalhos.
Para recriar o banco do zero sem perder nada: `db backup -y` (com o banco atual) e
depois `db create -y`."""

ACOES = {"info": "info", "situacao": "info", "move": "move", "mover": "move", "fix": "fix",
         "corrigir": "fix", "backup": "backup", "create": "create", "criar": "create"}


def criar_parser(prog: str = "plpython.py db") -> argparse.ArgumentParser:
    p = novo_parser(
        prog,
        "Cuida das pastas da biblioteca e do banco SQL (sql/biblioteca.sqlite3): mostra a situação, "
        "troca uma pasta de lugar acertando banco, M3Us e atalhos, guarda a identificação dentro dos "
        "MP3 e recria o banco do zero sem consultar a internet. Sem -y, só mostra o que faria.",
        EXEMPLOS,
    )
    p.add_argument("acao", nargs="?", default="info", choices=list(ACOES),
                   help="info (padrão), move ORIGEM DESTINO, fix, backup ou create")
    p.add_argument("caminhos", nargs="*", metavar="CAMINHO", help="com move: ORIGEM DESTINO")
    p.add_argument("-y", "--apply", action="store_true", help="grava; sem isto só mostra o que faria")
    p.add_argument("-c", "--csvfile", dest="base_dir", metavar="PASTA",
                   help="com create: pasta dos CSVs das playlists (padrão: ./csvs)")
    p.add_argument("-u", "--url-column", dest="row", type=int, default=2, metavar="N",
                   help="com create: coluna da URL no CSV, começando em 0 (padrão: 2 = videoUrl)")
    opcoes_pastas(p)
    opcoes_bancos(p)
    opcoes_verbose(p)
    return traduzir_ajuda(p)


def main(argv: list[str] | None = None) -> int:
    return executar(criar_parser().parse_args(argv))


def executar(args: argparse.Namespace) -> int:
    ativar_verbose(args)
    acao = ACOES[args.acao]
    if acao == "create":
        return _criar(args)
    try:
        conexao = abrir_banco(args)
    except FileNotFoundError as exc:
        if acao == "info":
            print(f"Ainda não há banco em {os.path.relpath(caminho_do_banco(args))}.")
            print("Ele é criado no primeiro download, ou a partir dos MP3 e CSVs que já existem "
                  "(sem internet): plpython.py db create -y")
            return 0
        print(f"Erro: {exc}", file=sys.stderr)
        return 1
    except (sqlite3.Error, OSError, RuntimeError) as exc:
        print(f"Erro: {exc}", file=sys.stderr)
        return 1
    try:
        pastas_da_biblioteca(conexao, args)
        if acao == "move":
            return _mover(conexao, args)
        if acao == "fix":
            return _consertar(conexao, args)
        if acao == "backup":
            return _backup(conexao, args)
        return _situacao(conexao, args)
    finally:
        conexao.close()


def _curto(caminho: str) -> str:
    if not caminho:
        return "—"
    try:
        relativo = os.path.relpath(caminho)
    except ValueError:  # outro disco no Windows
        return caminho
    return caminho if relativo.startswith(".." + os.sep + "..") else relativo


def _tamanho(bytes_: int) -> str:
    return f"{bytes_ / 1048576:.1f} MB" if bytes_ >= 1048576 else f"{bytes_ / 1024:.0f} KB"


# --------------------------------------------------------------------------- situação

def _situacao(conexao: sqlite3.Connection, args: argparse.Namespace) -> int:
    import banco
    from verbose import colorir

    arquivo = caminho_do_banco(args)
    print(f"Banco: {_curto(arquivo)} ({_tamanho(os.path.getsize(arquivo))}, formato {banco.ler_info(conexao, 'versao')})"
          + (f" · convertido de {banco.ler_info(conexao, 'convertido_de')}" if banco.ler_info(conexao, "convertido_de") else ""))
    for nome, rotulo in (("musicas", "Músicas"), ("playlists", "M3Us")):
        pasta = banco.pasta_guardada(conexao, nome)
        aviso = "" if os.path.isdir(pasta) else colorir("  (não existe)", "1;33")
        print(f"{rotulo + ':':<9} {_curto(pasta)}{aviso}")

    total = conexao.execute("SELECT COUNT(*) FROM music_tracks").fetchone()[0]
    downloads = dict(conexao.execute("SELECT download_status, COUNT(*) FROM music_tracks GROUP BY 1").fetchall())
    status = dict(conexao.execute("SELECT metadata_status, COUNT(*) FROM music_tracks GROUP BY 1").fetchall())
    print(f"\nMúsicas: {total} · baixadas {downloads.get(banco.CONCLUIDO, 0)} · com erro {downloads.get(banco.ERRO, 0)}"
          f" · ainda não baixadas {sum(n for s, n in downloads.items() if s not in (banco.CONCLUIDO, banco.ERRO))}")
    print(f"Conferência: CONFIRMADO {status.get(banco.CONFIRMADO, 0)} · NAO_CONFIRMADO "
          f"{status.get(banco.NAO_CONFIRMADO, 0)} · sem identificação {status.get('', 0)}")

    playlists = conexao.execute(
        """SELECT p.*, (SELECT COUNT(*) FROM playlist_items i WHERE i.playlist_id = p.id) AS itens
           FROM playlists p ORDER BY p.source, p.name COLLATE NOCASE""").fetchall()
    print(f"\nPlaylists: {len(playlists)}")
    problemas: list[str] = []
    for p in playlists:
        csv_abs, m3u_abs = banco.absoluto(conexao, p["csv_path"]), banco.absoluto(conexao, p["m3u_path"])
        origem = f"CSV {_curto(csv_abs)}" if p["source"] == "csv" else "Spotify"
        if p["source"] == "csv" and not (csv_abs and os.path.isfile(csv_abs)):
            origem += colorir(" (não achado)", "1;33")
            problemas.append(f"CSV da playlist '{p['name']}' não encontrado: o download liga de novo "
                             "quando achar o CSV (pelo nome ou pelo conteúdo)")
        m3u = _curto(m3u_abs) + ("" if m3u_abs and os.path.isfile(m3u_abs) else colorir(" (ainda não existe)", "2"))
        itens = f" · {p['itens']} música(s)" if p["source"] == "csv" else ""
        print(f"  {p['name']}: {origem} → {m3u}{itens}")

    faltando = [l for l in conexao.execute("SELECT video_id, audio_path FROM music_tracks WHERE audio_path != ''")
                if not os.path.isfile(banco.absoluto(conexao, l["audio_path"]))]
    sumiu = banco.biblioteca_sumiu(conexao, args.songs_dir, no_download=False)
    if sumiu:
        problemas.append(sumiu)
    elif faltando:
        indice = banco.indice_de_arquivos(args.songs_dir)
        achaveis = sum(1 for l in faltando if l["video_id"] in indice)
        if achaveis:
            problemas.append(f"{achaveis} MP3 não estão onde o banco diz, mas foram achados em outro lugar "
                             "(acerto automático no próximo comando, ou já: plpython.py db fix -y)")
        if len(faltando) > achaveis:
            problemas.append(f"{len(faltando) - achaveis} MP3 não existem mais (o download baixa de novo)")
    pasta_backup = os.path.join(os.path.dirname(arquivo), "backup")
    if os.path.isdir(pasta_backup) and os.listdir(pasta_backup):
        print(f"\nCópias de bancos anteriores: {_curto(pasta_backup)} ({len(os.listdir(pasta_backup))})")
    if problemas:
        print("\nPara conferir:")
        for texto in problemas:
            print(f"  {colorir('•', '33')} {texto}")
    else:
        print("\nNada para acertar.")
    print("\nTrocar uma pasta de lugar ou de nome: plpython.py db move ORIGEM DESTINO\n"
          "Recriar o banco sem internet: plpython.py db backup -y e depois plpython.py db create -y")
    return 0


# --------------------------------------------------------------------------- move

def _consertar_atalhos(raiz: str, origem: str, destino: str, *, movido: bool, aplicar: bool) -> tuple[int, int]:
    """Atalhos (links) dos artistas secundários afetados pela mudança: os que apontam para
    dentro do que foi movido e os que foram junto. `movido`: a pasta já está no destino."""
    import banco

    acertados = falhas = 0
    if not os.path.isdir(raiz):
        return acertados, falhas
    for pasta, subpastas, arquivos in os.walk(raiz, followlinks=False):
        for nome in arquivos + subpastas:
            link = os.path.join(pasta, nome)
            if not os.path.islink(link):
                continue
            texto = os.readlink(link)
            antes = (banco.traduzir(link, destino, origem) or link) if movido else link
            depois = link if movido else (banco.traduzir(link, origem, destino) or link)
            alvo_antes = texto if os.path.isabs(texto) else os.path.normpath(os.path.join(os.path.dirname(antes), texto))
            alvo_depois = banco.traduzir(alvo_antes, origem, destino)
            if alvo_depois is None and antes == depois:
                continue  # nem o atalho nem o MP3 dele mudaram de lugar
            alvo_depois = alvo_depois or alvo_antes
            novo = alvo_depois if os.path.isabs(texto) else os.path.relpath(alvo_depois, os.path.dirname(depois))
            if novo == texto:
                continue
            acertados += 1
            if aplicar:
                try:
                    os.unlink(link)
                    os.symlink(novo, link)
                except OSError:
                    falhas += 1
    return acertados, falhas


def _mover(conexao: sqlite3.Connection, args: argparse.Namespace) -> int:
    import banco
    import m3u

    if len(args.caminhos) != 2:
        print("Use: plpython.py db move ORIGEM DESTINO   (ex.: db move songs1 songs)", file=sys.stderr)
        return 2
    origem, destino = (os.path.abspath(c) for c in args.caminhos)
    mesmo_lugar = m3u.chave(origem) == m3u.chave(destino)
    if mesmo_lugar and origem == destino:
        print("ORIGEM e DESTINO são o mesmo lugar.", file=sys.stderr)
        return 2
    pasta_banco = banco.pasta(conexao)
    if banco.dentro(pasta_banco, origem):
        print(f"A pasta do banco ({_curto(pasta_banco)}) fica onde está: os caminhos guardados são relativos "
              "a ela. Para mudar tudo de lugar, mova a pasta do projeto inteira.", file=sys.stderr)
        return 2
    if not mesmo_lugar and banco.dentro(destino, origem):
        print("Não dá para mover uma pasta para dentro dela mesma.", file=sys.stderr)
        return 2
    existe_origem, existe_destino = os.path.lexists(origem), os.path.lexists(destino)
    ja_movida = not existe_origem and existe_destino
    if not existe_origem and not existe_destino:
        print(f"Não achei {_curto(origem)} (nem {_curto(destino)}).", file=sys.stderr)
        return 1
    if existe_origem and existe_destino and not mesmo_lugar:
        print(f"{_curto(destino)} já existe. Escolha outro nome, ou junte as pastas à mão e rode "
              f"`plpython.py db fix -y` (o programa não mistura pastas para não sobrescrever nada).", file=sys.stderr)
        return 1

    # O que muda (contado antes de mexer em qualquer coisa).
    contagem = banco.atualizar_caminhos(conexao, origem, destino, aplicar=False)
    pastas = [(banco.traduzir(p, origem, destino) or p) if ja_movida else p
              for p in banco.pastas_m3u(conexao, [args.playlist_dir])]
    arquivos_m3u = m3u.arquivos(pastas)
    m3u_junto = [a for a in arquivos_m3u if banco.dentro(a, destino if ja_movida else origem)]
    linhas = sum(m3u.reescrever(a, lambda c: banco.traduzir(c, origem, destino), aplicar=False)
                 for a in arquivos_m3u if a not in m3u_junto)
    raiz_musicas = args.songs_dir
    raiz_agora = (banco.traduzir(raiz_musicas, origem, destino) or raiz_musicas) if ja_movida else raiz_musicas
    atalhos, _ = _consertar_atalhos(raiz_agora, origem, destino, movido=ja_movida, aplicar=False)
    junto_depois = {m3u.chave(banco.traduzir(a, origem, destino) or a) for a in m3u_junto}

    tipo = "arquivo" if os.path.isfile(destino if ja_movida else origem) else "pasta"
    print(f"{'Já movida' if ja_movida else 'Mover'}: {_curto(origem)} → {_curto(destino)} ({tipo})")
    print(f"  banco: {contagem['musicas']} MP3, {contagem['csvs']} CSV(s), {contagem['m3us']} M3U(s)"
          + (", pasta da biblioteca guardada" if contagem["pastas"] else ""))
    print(f"  M3Us: {linhas} linha(s) acertada(s) em outras M3Us"
          + (f"; {len(m3u_junto)} M3U(s) vão junto e têm os caminhos acertados" if m3u_junto else ""))
    if atalhos:
        print(f"  atalhos de artistas secundários: {atalhos}")
    if not args.apply:
        print("\nSimulação: nada foi mudado. Para fazer: repita com -y")
        return 0

    if not ja_movida:
        try:
            os.makedirs(os.path.dirname(destino), exist_ok=True)
            if mesmo_lugar:  # só maiúsculas/minúsculas (Windows): passa por um nome temporário
                temporario = destino + ".movendo"
                os.rename(origem, temporario)
                os.rename(temporario, destino)
            else:
                shutil.move(origem, destino)
        except OSError as exc:
            print(f"Não foi possível mover: {exc}. Nada foi mudado no banco nem nas M3Us.", file=sys.stderr)
            return 1
        print(f"Movido: {_curto(origem)} → {_curto(destino)}")
    banco.atualizar_caminhos(conexao, origem, destino, aplicar=True)
    acertadas = 0
    for arquivo in m3u.arquivos([banco.traduzir(p, origem, destino) or p for p in pastas]):
        # Uma M3U que foi junto com a pasta: os caminhos dela são lidos de onde ela estava.
        antes = banco.traduzir(arquivo, destino, origem) if m3u.chave(arquivo) in junto_depois else None
        acertadas += m3u.reescrever(arquivo, lambda c: banco.traduzir(c, origem, destino),
                                    pasta_antes=os.path.dirname(antes) if antes else "")
    raiz_agora = banco.traduzir(raiz_musicas, origem, destino) or raiz_musicas
    feitos, falhas = _consertar_atalhos(raiz_agora, origem, destino, movido=True, aplicar=True)
    print(f"Banco acertado; {acertadas} linha(s) de M3U acertada(s)"
          + (f"; {feitos - falhas} atalho(s) refeito(s)" if feitos else "")
          + (f" ({falhas} não deu: rode como administrador ou use --no-artist-links)" if falhas else "") + ".")
    if m3u.pasta_das_copias():
        print(f"Cópia das M3Us anteriores: {_curto(m3u.pasta_das_copias())}")
    for nome, rotulo in (("musicas", "músicas"), ("playlists", "M3Us")):
        if banco.traduzir(getattr(args, "songs_dir" if nome == "musicas" else "playlist_dir"), origem, destino):
            print(f"A pasta de {rotulo} agora é {_curto(banco.pasta_guardada(conexao, nome))} "
                  "(os outros comandos já usam ela sem precisar de -s/-p).")
    return 0


# --------------------------------------------------------------------------- fix

def _consertar(conexao: sqlite3.Connection, args: argparse.Namespace) -> int:
    import banco
    import m3u

    indice = banco.indice_de_arquivos(args.songs_dir)
    pastas = banco.pastas_m3u(conexao, [args.playlist_dir])
    relatorio = banco.reparar_caminhos(conexao, args.songs_dir, pastas, indice=indice, aplicar=args.apply)
    outras = m3u.reparar(m3u.arquivos(pastas), indice, aplicar=args.apply)
    linhas = sum(relatorio["m3u"].values()) + sum(outras.values())
    print(f"Banco: {relatorio['banco']} MP3 achado(s) em outro lugar"
          + (f"; {relatorio['sem_arquivo']} sem o arquivo (o download baixa de novo)" if relatorio["sem_arquivo"] else ""))
    print(f"M3Us: {linhas} linha(s) apontando para um MP3 que mudou de lugar")
    sem_csv = [l["name"] for l in conexao.execute("SELECT name, csv_path FROM playlists WHERE source = 'csv'")
               if not os.path.isfile(banco.absoluto(conexao, l["csv_path"]))]
    if sem_csv:
        print(f"Playlists com o CSV não encontrado: {', '.join(sem_csv)} (o download liga de novo quando achar o CSV)")
    if not args.apply and (relatorio["banco"] or linhas):
        print("\nSimulação: nada foi mudado. Para acertar: plpython.py db fix -y")
    elif args.apply and m3u.pasta_das_copias():
        print(f"Cópia das M3Us anteriores: {_curto(m3u.pasta_das_copias())}")
    return 0


# --------------------------------------------------------------------------- backup

def _backup(conexao: sqlite3.Connection, args: argparse.Namespace) -> int:
    import banco

    try:
        import mutagen.id3  # noqa: F401
    except ImportError:
        print("Precisa da biblioteca mutagen: pip install -r requirements.txt", file=sys.stderr)
        return 1
    linhas = conexao.execute("SELECT video_key, audio_path, result_json FROM music_tracks "
                             "WHERE result_json != '' AND audio_path != '' ORDER BY video_key").fetchall()
    sem_arquivo = em_dia = mudam = erros = 0
    for numero, linha in enumerate(linhas, 1):
        caminho = banco.absoluto(conexao, linha["audio_path"])
        if not os.path.isfile(caminho):
            sem_arquivo += 1
            continue
        try:
            if banco.gravar_dados_no_mp3(caminho, json.loads(linha["result_json"]), aplicar=args.apply):
                mudam += 1
            else:
                em_dia += 1
        except Exception as exc:  # noqa: BLE001 - mostra e segue
            erros += 1
            print(f"  ✗ {_curto(caminho)}: {exc}")
        if args.apply and numero % 200 == 0:
            print(f"  {numero} de {len(linhas)}…")
    acao = "receberam" if args.apply else "vão receber"
    print(f"{mudam} MP3 {acao} a identificação (tag {banco.TAG_DADOS}); {em_dia} já estavam em dia"
          + (f"; {sem_arquivo} sem o arquivo" if sem_arquivo else "") + (f"; {erros} com erro" if erros else "") + ".")
    if not args.apply and mudam:
        print("Simulação: nenhum MP3 foi mudado. Para gravar: plpython.py db backup -y")
    elif args.apply:
        print("Com isso o banco pode ser recriado do zero sem internet: plpython.py db create -y")
    return 1 if erros else 0


# --------------------------------------------------------------------------- create

def _pastas_para_criar(args: argparse.Namespace, arquivo: str) -> tuple[str, str]:
    """Pastas para recriar: a opção (-s/-p), senão a guardada no banco atual, senão o padrão."""
    musicas, playlists = args.songs_dir, args.playlist_dir
    if (not musicas or not playlists) and os.path.isfile(arquivo):
        try:
            conexao = sqlite3.connect("file:" + urllib.request.pathname2url(arquivo) + "?mode=ro", uri=True)
            pasta_db = os.path.dirname(arquivo)
            guardadas = {k: v for k, v in conexao.execute("SELECT chave, valor FROM info WHERE chave LIKE 'pasta_%'")}
            conexao.close()
            musicas = musicas or (os.path.join(pasta_db, guardadas["pasta_musicas"]) if guardadas.get("pasta_musicas") else "")
            playlists = playlists or (os.path.join(pasta_db, guardadas["pasta_playlists"])
                                      if guardadas.get("pasta_playlists") else "")
        except sqlite3.Error:
            pass
    return os.path.abspath(musicas or "songs"), os.path.abspath(playlists or "playlists")


def _e_playlist(caminho: str, coluna: int) -> bool:
    """CSV de playlist do YouTube: tem um link na coluna da URL (spotify.csv e outros, não)."""
    try:
        with open(caminho, encoding="utf-8-sig", newline="") as arquivo:
            leitor = csv.reader(arquivo)
            next(leitor, None)
            for _, linha in zip(range(20), leitor):
                if linha and -len(linha) <= coluna < len(linha) and \
                        linha[coluna].strip().lower().startswith(("http://", "https://")):
                    return True
    except (OSError, csv.Error, UnicodeDecodeError):
        return False
    return False


def _csvs_para_criar(args: argparse.Namespace) -> list[str]:
    """Os CSVs de playlist da pasta (e das subpastas, como csvs/OTHER/)."""
    pasta = os.path.abspath(args.base_dir) if args.base_dir else os.path.abspath("csvs")
    if os.path.isfile(pasta):
        return [pasta]
    achados = []
    for raiz, subpastas, nomes in os.walk(pasta):
        subpastas[:] = sorted(n for n in subpastas if not n.startswith(".") and n not in ("sql", "songs", "playlists"))
        achados += [os.path.join(raiz, n) for n in sorted(nomes) if n.lower().endswith(".csv")]
    return [c for c in achados if _e_playlist(c, args.row)]


def _registrar_csv(conexao: sqlite3.Connection, csv_path: str, pasta_m3u: str, coluna: int) -> tuple[int, int]:
    """Playlist do CSV no banco, sem internet: as músicas que já estão no disco entram;
    as outras ficam PENDENTE (o próximo download baixa). Devolve (no disco, pendentes)."""
    import banco
    import pltube

    assinatura = banco.assinatura_csv(csv_path)
    nome = os.path.splitext(os.path.basename(csv_path))[0]
    playlist = banco.playlist_do_csv(conexao, csv_path, assinatura, os.path.join(pasta_m3u, nome + ".m3u"))
    banco.limpar_itens(conexao, playlist["id"])
    primeira_pendente, total, no_disco, pendentes = None, 0, 0, 0
    with open(csv_path, encoding="utf-8-sig", newline="") as arquivo:
        leitor = csv.reader(arquivo)
        next(leitor, None)
        for posicao, linha in enumerate(leitor):
            total = posicao + 1
            if not linha or not (-len(linha) <= coluna < len(linha)):
                continue
            url = linha[coluna].strip()
            if not url.lower().startswith(("http://", "https://")):
                continue
            video_key, video_id = pltube.obter_chave_video(url)
            faixa = banco.ler_faixa(conexao, video_key)
            if faixa and faixa["download_status"] == banco.CONCLUIDO and os.path.isfile(faixa["audio_path"]):
                banco.salvar_item(conexao, playlist["id"], posicao, video_key)
                no_disco += 1
                continue
            if faixa is None:
                banco.registrar_download(conexao, video_key, url, banco.PENDENTE, video_id=video_id)
            pendentes += 1
            if primeira_pendente is None:
                primeira_pendente = posicao
    completo = primeira_pendente is None
    banco.salvar_progresso(conexao, playlist["id"], assinatura, total if completo else primeira_pendente, completo, total)
    return no_disco, pendentes


def _criar(args: argparse.Namespace) -> int:
    import banco
    import pltube

    arquivo = caminho_do_banco(args)
    pasta_sql = os.path.dirname(arquivo)
    musicas, playlists = _pastas_para_criar(args, arquivo)
    csvs = _csvs_para_criar(args)
    indice = banco.indice_de_arquivos(musicas)
    todos_mp3 = 0  # arquivos de verdade (os atalhos dos artistas secundários não contam)
    if os.path.isdir(musicas):
        for raiz, _, nomes in os.walk(musicas):
            todos_mp3 += sum(1 for n in nomes if n.lower().endswith(".mp3")
                             and not os.path.islink(os.path.join(raiz, n)))
    try:
        import mutagen.id3  # noqa: F401
        tem_mutagen = True
    except ImportError:
        tem_mutagen = False
    if tem_mutagen and len(indice) > 200:
        print(f"Lendo as tags de {len(indice)} MP3…")
    lidos = {vid: banco.ler_tags_pltube(caminho) for vid, caminho in indice.items()}
    com_dados = sum(1 for vid, (resultado, _) in lidos.items()
                    if resultado and str(resultado.get("video_id") or "") == vid)
    antigos = [c for c in (arquivo, os.path.join(pasta_sql, "downloads.sqlite3"), os.path.join(pasta_sql, "musicas.sqlite3"))
               if os.path.isfile(c)]

    print(f"Recriar {_curto(arquivo)} do zero, sem internet, a partir de:")
    print(f"  {len(indice)} MP3 em {_curto(musicas)}: {com_dados} com a identificação guardada no próprio MP3, "
          f"{len(indice) - com_dados} identificados de novo pelas tags e pela pasta")
    if todos_mp3 > len(indice):
        print(f"  ({todos_mp3 - len(indice)} arquivo(s) .mp3 sem o [ID do vídeo] no nome ficam de fora, como sempre)")
    print(f"  {len(csvs)} CSV(s) de playlist" + (f" em {_curto(os.path.dirname(csvs[0]))}" if csvs else
                                                   " (use -c PASTA para indicar onde estão)"))
    if antigos:
        print(f"  O banco atual vai para {_curto(os.path.join(pasta_sql, 'backup'))}/ (nada é apagado). "
              "As M3Us e os MP3 não são mexidos.")
        if com_dados < len(indice):
            print("  Dica: antes, `plpython.py db backup -y` guarda a identificação de todos os MP3 com o banco "
                  "atual; assim nada precisa ser identificado de novo.")
    if not tem_mutagen:
        print("  Aviso: sem a biblioteca mutagen não dá para ler as tags (pip install -r requirements.txt).")
    if not indice and not csvs:
        print("Nada para recriar: nenhum MP3 com [ID] no nome e nenhum CSV.")
        return 1
    if not args.apply:
        print("\nSimulação: nada foi mudado. Para recriar: plpython.py db create -y")
        return 0

    if antigos:
        copia = os.path.join(pasta_sql, "backup", "recriado-" + time.strftime("%Y%m%d-%H%M%S"))
        os.makedirs(copia, exist_ok=True)
        for antigo in antigos:
            for sufixo in ("", "-journal", "-wal", "-shm"):
                if os.path.exists(antigo + sufixo):
                    shutil.move(antigo + sufixo, os.path.join(copia, os.path.basename(antigo) + sufixo))
        print(f"Banco anterior guardado em {_curto(copia)}")
    if getattr(args, "artists_db", None):
        pltube.ARTISTAS_DB = os.path.abspath(args.artists_db)
    conexao = banco.abrir(arquivo, artistas_db=pltube.ARTISTAS_DB, converter=False)
    try:
        banco.guardar_pasta(conexao, "musicas", musicas)
        banco.guardar_pasta(conexao, "playlists", playlists)
        pltube.SONGS_DIR, pltube.PLAYLISTS_DIR = musicas, playlists
        pltube.LOG_FILE = os.path.join(os.getcwd(), "Logs.txt")
        pltube.YTMUSIC = None  # nada de internet
        pendentes_mp3, restaurados, duvidosos = [], 0, set()
        for video_id, caminho in sorted(indice.items(), key=lambda item: item[1]):
            resultado, status = lidos[video_id]
            url = f"https://www.youtube.com/watch?v={video_id}"
            if resultado and pltube.restaurar_do_mp3(conexao, f"youtube:{video_id}", url, caminho, resultado):
                restaurados += 1
            else:
                pendentes_mp3.append((video_id, caminho))
                if status == banco.NAO_CONFIRMADO:  # palpite antigo: a pasta não confirma o artista
                    duvidosos.add(os.path.basename(os.path.dirname(caminho)))
        pltube.ARTISTAS_CONHECIDOS[:] = pltube.carregar_artistas_conhecidos(conexao)
        pltube.ARTISTAS = pltube.carregar_artistas(conexao, duvidosos)
        for video_id, caminho in pendentes_mp3:
            pltube.restaurar_faixa_local(conexao, f"youtube:{video_id}", f"https://www.youtube.com/watch?v={video_id}",
                                         caminho)
        no_disco = faltam = 0
        for csv_path in csvs:
            a, b = _registrar_csv(conexao, csv_path, playlists, args.row)
            no_disco, faltam = no_disco + a, faltam + b
        status = dict(conexao.execute("SELECT metadata_status, COUNT(*) FROM music_tracks "
                                      "WHERE audio_path != '' GROUP BY 1").fetchall())
        print(f"Banco recriado sem internet: {len(indice)} música(s) "
              f"({restaurados} com a identificação do próprio MP3, {len(pendentes_mp3)} pelas tags e pela pasta) · "
              f"CONFIRMADO {status.get(banco.CONFIRMADO, 0)} · NAO_CONFIRMADO {status.get(banco.NAO_CONFIRMADO, 0)}")
        print(f"Playlists: {len(csvs)} CSV(s), {no_disco} música(s) já no disco"
              + (f", {faltam} ainda não baixada(s) (o próximo download baixa)" if faltam else "") + ".")
    finally:
        conexao.close()
    return 0
