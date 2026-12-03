"""Opções e ajustes compartilhados entre os arquivos de comandos."""

from __future__ import annotations

import argparse
import os
import textwrap


def novo_parser(prog: str, descricao: str, exemplos: str) -> argparse.ArgumentParser:
    return argparse.ArgumentParser(
        prog=prog,
        description=textwrap.fill(descricao, 79),
        epilog="exemplos:\n" + exemplos,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )


def traduzir_ajuda(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    parser._optionals.title = "opções"
    parser._positionals.title = "argumentos"
    for acao in parser._actions:
        if isinstance(acao, argparse._HelpAction):
            acao.help = "mostra esta ajuda e sai"
    return parser


def opcoes_pastas(p: argparse.ArgumentParser) -> None:
    p.add_argument("-s", "--songs-dir", dest="songs_dir", metavar="PASTA",
                   help="pasta das músicas (padrão: ./songs)")
    p.add_argument("-p", "--playlist-dir", dest="playlist_dir", metavar="PASTA",
                   help="pasta das M3Us (padrão: ./playlists)")


BANCO_PADRAO = os.path.join("sql", "biblioteca.sqlite3")


def opcoes_bancos(p: argparse.ArgumentParser) -> argparse._ArgumentGroup:
    g = p.add_argument_group("banco SQLite (avançado)")
    g.add_argument("--db", default=BANCO_PADRAO, metavar="ARQ",
                   help="banco da biblioteca: músicas, playlists e progresso (padrão: ./sql/biblioteca.sqlite3)")
    g.add_argument("--artists-db", dest="artists_db", metavar="ARQ",
                   help="banco de artistas e variações (padrão: artistas.sqlite3 na pasta do --db)")
    # Formato antigo (até a versão 2): só para converter bancos que não estavam em ./sql/.
    g.add_argument("--downloads-db", default=None, help=argparse.SUPPRESS)
    g.add_argument("--metadata-db", default=None, help=argparse.SUPPRESS)
    return g


def caminho_do_banco(args: argparse.Namespace) -> str:
    caminho = getattr(args, "db", None) or BANCO_PADRAO
    return caminho if os.path.isabs(caminho) else os.path.join(os.getcwd(), caminho)


def abrir_banco(args: argparse.Namespace, *, exigir: bool = True):
    """Abre o banco da biblioteca (convertendo os antigos na primeira vez).

    Com `exigir`, avisa em vez de criar um banco vazio quando não há nenhum (nem antigo)."""
    import banco
    import pltube

    caminho = caminho_do_banco(args)
    antigos = [os.path.abspath(c) if c else "" for c in (getattr(args, "downloads_db", None),
                                                          getattr(args, "metadata_db", None))]
    if exigir and not os.path.isfile(caminho) and not banco.encontrar_bancos_antigos(caminho, antigos):
        raise FileNotFoundError(
            f"banco não encontrado: {caminho}\n"
            "Rode o comando na mesma pasta onde rodou o download, ou use --db. Para criar o banco "
            "a partir dos MP3 e CSVs que já existem (sem internet): plpython.py db create -y")
    if getattr(args, "artists_db", None):
        pltube.ARTISTAS_DB = os.path.abspath(args.artists_db)
    return banco.abrir(caminho, artistas_db=pltube.ARTISTAS_DB, antigos=antigos)


def pastas_da_biblioteca(conexao, args: argparse.Namespace) -> tuple[str, str]:
    """Pasta das músicas e das M3Us: a da opção (-s/-p), senão a guardada no banco
    (que o `db move` troca), senão ./songs e ./playlists. Também ajusta o pltube."""
    import banco
    import pltube

    musicas = banco.escolher_pasta(conexao, "musicas", getattr(args, "songs_dir", None), "songs")
    playlists = banco.escolher_pasta(conexao, "playlists", getattr(args, "playlist_dir", None), "playlists")
    args.songs_dir, args.playlist_dir = musicas, playlists
    pltube.SONGS_DIR, pltube.PLAYLISTS_DIR = musicas, playlists
    pltube.LOG_FILE = os.path.join(os.getcwd(), "Logs.txt")
    return musicas, playlists


def reparar_caminhos(conexao, args: argparse.Namespace) -> None:
    """Acerta banco e M3Us se MP3 mudaram de lugar por fora (pasta renomeada etc.)."""
    import banco

    relatorio = banco.reparar_caminhos(conexao, args.songs_dir, banco.pastas_m3u(conexao, [args.playlist_dir]))
    if relatorio["banco"]:
        print(banco.texto_do_reparo(relatorio))


NAVEGADORES = ("firefox", "chrome", "chromium", "brave", "edge", "opera", "vivaldi", "whale", "safari")


def opcoes_conta(p: argparse.ArgumentParser) -> None:
    """Conta do Google via cookies (o único login que o YouTube aceita no yt-dlp)."""
    g = p.add_argument_group(
        "conta do Google (playlists privadas, curtidas, vídeos restritos a quem está logado)"
    )
    g.add_argument(
        "-b", "--cookies-from-browser", dest="cookies_navegador", metavar="NAVEGADOR[:PERFIL]",
        default=os.environ.get("PLPYTHON_COOKIES_FROM_BROWSER") or None,
        help="usa a conta já logada no navegador; recomendado: firefox. Chrome/Edge/Brave no "
             "Windows costumam falhar (criptografia app-bound). Também lido da variável "
             "PLPYTHON_COOKIES_FROM_BROWSER",
    )
    g.add_argument(
        "-k", "--cookies", dest="cookies_arquivo", metavar="ARQUIVO.txt",
        default=os.environ.get("PLPYTHON_COOKIES") or None,
        help="arquivo cookies.txt (formato Netscape) exportado do youtube.com; também lido da "
             "variável PLPYTHON_COOKIES. Guarde-o com cuidado: dá acesso à sua conta",
    )


def cookies_ytdlp(args: argparse.Namespace) -> dict:
    """Converte as opções de conta para os parâmetros do yt-dlp."""
    navegador = getattr(args, "cookies_navegador", None)
    arquivo = getattr(args, "cookies_arquivo", None)
    if navegador and arquivo:
        raise SystemExit("Use --cookies-from-browser OU --cookies, não os dois.")
    if arquivo:
        caminho = os.path.abspath(os.path.expanduser(arquivo))
        if not os.path.isfile(caminho):
            raise SystemExit(f"Arquivo de cookies não encontrado: {caminho}")
        return {"cookiefile": caminho}
    if navegador:
        nome, _, perfil = navegador.partition(":")
        nome = nome.strip().casefold()
        if nome not in NAVEGADORES:
            raise SystemExit(f"Navegador não suportado: {nome}. Use um de: {', '.join(NAVEGADORES)}")
        return {"cookiesfrombrowser": (nome, perfil.strip() or None, None, None)}
    return {}


def descrever_conta(cookies: dict) -> str:
    if "cookiefile" in cookies:
        return f"cookies do arquivo {os.path.basename(cookies['cookiefile'])}"
    if "cookiesfrombrowser" in cookies:
        nome, perfil = cookies["cookiesfrombrowser"][:2]
        return f"conta logada no {nome}" + (f" (perfil {perfil})" if perfil else "")
    return ""


def opcoes_verbose(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "-v", "--verbose", dest="verbose", action="count", default=0,
        help="mostra detalhes, como no nmap: -v (erros silenciosos, consultas ao SQL/YouTube, de onde "
             "veio o artista e os sinais de erro), -vv (tudo: busca no YouTube Music, metadados campo a "
             "campo, tags), -vvv (também a depuração do yt-dlp)",
    )


def ativar_verbose(args: argparse.Namespace) -> None:
    import verbose

    nivel = getattr(args, "verbose", 0) or 0
    verbose.definir(nivel)
    if nivel:
        nomes = {1: "-v", 2: "-vv"}
        print(f"Modo detalhado {nomes.get(nivel, '-vvv')} ativo.")
