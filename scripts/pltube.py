"""Motor do download (usado pelo comando `plpython.py download`/`update`).

Lê os CSVs, consulta o YouTube, identifica a música (identificar_musica, pelo YouTube Music),
baixa o áudio, grava tags e capa, organiza as pastas e gera as M3Us. Não é
executado diretamente: use `python plpython.py download ...`.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

import banco
import m3u
import progresso
import verbose
from verbose import curto, v, vv, vvv
import identificar_musica
from textos import (
    _DESCRICAO_REUPLOAD,
    _normalize_text as _normalizar_texto,
    dividir_artistas, ler_descricao_youtube_music, normalize_isrc,
)

try:
    import yt_dlp
except ImportError:  # Mantém helpers e testes importáveis sem a dependência instalada.
    yt_dlp = None


BASE_DIR = os.getcwd()  # usada SOMENTE para ler os CSVs
WORK_DIR = os.getcwd()  # pasta de execução: songs/, playlists/, sql/, Logs.txt e planilha
SONGS_DIR = os.path.join(WORK_DIR, "songs")
PLAYLISTS_DIR = os.path.join(WORK_DIR, "playlists")
LOG_FILE = os.path.join(WORK_DIR, "Logs.txt")
ROW = 2
ARTIST_LINKS = False
ESPERAR_BLOQUEIO = False
CONFIRMADO = identificar_musica.CONFIRMADO
NAO_CONFIRMADO = identificar_musica.NAO_CONFIRMADO
STATUS_REVISAO = (NAO_CONFIRMADO,)
YTMUSIC: identificar_musica.ClienteYTMusic | None = None
FAIXAS_PARA_PERGUNTAR: list[str] = []  # download --ask: faixas desta execução não confirmadas
ARTISTAS_DB = ""  # --artists-db; vazio = artistas.sqlite3 ao lado do banco de músicas
ARTISTAS_CONHECIDOS: list[str] = []  # nomes e variações do banco de artistas
# Pastas de songs/ + banco de artistas, lidos uma vez por execução e guardados na memória.
ARTISTAS: identificar_musica.ArtistasConhecidos | None = None
CAPAS_BAIXADAS: dict[str, bytes | None] = {}  # cache das capas por URL nesta execução
# Falhas de rede/servidor (502/503, timeout): somem em segundos ou minutos.
MAX_TENTATIVAS_BLOQUEIO = 6
ESPERA_INICIAL_SEGUNDOS = 30
ESPERA_MAXIMA_SEGUNDOS = 600
# Limite da sessão ("try again later", 429, "not a bot"): segundo o próprio
# yt-dlp, o YouTube limita a sessão "por até uma hora". Insistir antes disso só
# prolonga o bloqueio, então as esperas são longas e passam de 1 hora no total.
ESPERAS_LIMITE_SESSAO = (5 * 60, 15 * 60, 30 * 60, 60 * 60)
# Pausa entre vídeos, como recomenda a wiki do yt-dlp (5-10 s). O tempo gasto com
# YouTube Music/download conta, então só espera o que faltar.
PAUSA_YOUTUBE = (5.0, 10.0)
PAUSA_ENTRE_REQUISICOES = 0.75  # dentro de uma mesma consulta (preset "-t sleep" do yt-dlp)
_ULTIMA_CONSULTA_YOUTUBE: float | None = None
# Metadados já lidos nesta execução: o download reaproveita em vez de consultar de novo.
INFO_YOUTUBE: dict[str, dict[str, Any]] = {}
# Conta do Google (cookies) para o yt-dlp: {"cookiesfrombrowser": (...)} ou {"cookiefile": ...}
COOKIES_YTDLP: dict[str, Any] = {}
M3U_EXPLICITA = False  # -p nesta execução: as M3Us vão para lá (senão, ficam onde já estão)
_DICA_LOGIN_MOSTRADA = False
MAX_INFO_YOUTUBE = 50


def verificar_diretorios(args: argparse.Namespace) -> None:
    """--csvfile aponta para os CSVs; diretórios de saída ficam na pasta de execução."""
    global BASE_DIR, WORK_DIR, SONGS_DIR, PLAYLISTS_DIR, LOG_FILE, ROW, ARTIST_LINKS
    global ESPERAR_BLOQUEIO, PAUSA_YOUTUBE, COOKIES_YTDLP
    global ARTISTAS_DB, M3U_EXPLICITA

    caminho_csv = os.path.abspath(args.base_dir or os.getcwd())
    if os.path.isfile(caminho_csv):
        # --csvfile apontando para um arquivo: processa só ele.
        if not getattr(args, "lista", None):
            args.lista = caminho_csv
        caminho_csv = os.path.dirname(caminho_csv)
    BASE_DIR = caminho_csv
    # --csvfile só indica onde estão os CSVs; songs/, playlists/, sql/, log e
    # planilha ficam na pasta de onde o programa foi iniciado.
    WORK_DIR = os.path.abspath(getattr(args, "work_dir", None) or os.getcwd())
    padrao_musicas = os.path.join(WORK_DIR, "songs")
    SONGS_DIR = os.path.abspath(args.songs_dir) if args.songs_dir else padrao_musicas
    PLAYLISTS_DIR = (
        os.path.abspath(args.playlist_dir)
        if args.playlist_dir
        else os.path.join(WORK_DIR, "playlists")
    )
    M3U_EXPLICITA = bool(args.playlist_dir)
    LOG_FILE = os.path.abspath(args.log_file) if args.log_file else os.path.join(WORK_DIR, "Logs.txt")
    ROW = args.row
    ARTIST_LINKS = args.artist_links
    ESPERAR_BLOQUEIO = args.esperar_bloqueio
    COOKIES_YTDLP = dict(getattr(args, "cookies_ytdlp", None) or {})
    pausa = getattr(args, "pausa", None)
    if pausa is not None:
        PAUSA_YOUTUBE = tuple(pausa)
    ARTISTAS_DB = os.path.abspath(args.artists_db) if getattr(args, "artists_db", None) else ""


def registrar_erro(url: str, motivo: str, playlist: str = "") -> None:
    """Registra falhas sem interromper o processamento do restante da playlist."""
    v("Erro", f"{curto(motivo, 160)}  ({url})")
    try:
        pasta = os.path.dirname(LOG_FILE)
        if pasta:
            os.makedirs(pasta, exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as arquivo:
            arquivo.write(f"Link: {url} | Motivo: {motivo} | CSV: {playlist}\n")
    except OSError as exc:
        print(f"Não foi possível gravar o log {LOG_FILE}: {exc}")


class MeuLogger:
    """Adapta mensagens do yt-dlp ao log do programa."""

    def __init__(self, url: str, csv_file: str = "") -> None:
        self.url = url
        self.playlist = csv_file
        self.errors: list[str] = []

    def debug(self, msg: str) -> None:
        vvv("yt-dlp", msg)

    def warning(self, msg: str) -> None:
        vv("yt-dlp", f"aviso: {msg}")

    def error(self, msg: str) -> None:
        self.errors.append(str(msg))
        print(f"Erro capturado: {msg}")
        registrar_erro(self.url, msg, self.playlist)


class BloqueioTemporarioYouTube(RuntimeError):
    """Sinaliza que o YouTube está recusando temporariamente novas requisições."""


_SINAIS_LIMITE_SESSAO = (
    "try again later", "rate-limited", "rate limited", "rate limit", "ratelimit",
    "http error 429", "429: too many requests", "too many requests",
    "not a bot", "captcha", "temporarily blocked", "unusual traffic", "automated queries",
)
_SINAIS_REDE = (
    "http error 502", "http error 503", "http error 504", "service unavailable",
    "bad gateway", "connection reset", "timed out", "timeout",
)


def tipo_bloqueio(mensagem: str) -> str:
    """"sessao" (o YouTube limitou a sessão), "rede" (falha passageira) ou ""."""
    texto = mensagem.casefold().replace("’", "'")
    if any(sinal in texto for sinal in _SINAIS_LIMITE_SESSAO):
        return "sessao"
    if any(sinal in texto for sinal in _SINAIS_REDE):
        return "rede"
    return ""


def _minutos(segundos: float) -> str:
    return f"{segundos / 60:.0f} min" if segundos >= 60 else f"{segundos:.0f} s"


_SINAIS_LOGIN = (
    "sign in to confirm your age", "age-restricted", "private video", "members-only",
    "join this channel", "login required", "requires authentication", "cookies",
)


def dica_login(mensagem: str) -> None:
    """Uma vez por execução, avisa que o vídeo exige uma conta logada."""
    global _DICA_LOGIN_MOSTRADA
    texto = mensagem.casefold().replace("’", "'")
    if _DICA_LOGIN_MOSTRADA or not any(sinal in texto for sinal in _SINAIS_LOGIN):
        return
    _DICA_LOGIN_MOSTRADA = True
    if COOKIES_YTDLP:
        print("Este vídeo exige login e a conta usada não tem acesso (ou os cookies expiraram; "
              "exporte de novo).")
    else:
        print("Este vídeo exige uma conta logada (privado, +18 ou só para membros). "
              "Rode com --cookies-from-browser firefox para usar a sua conta do Google.")


def aguardar_vez_youtube() -> None:
    """Espaça as consultas ao YouTube (5-10 s por padrão), descontando o tempo
    que já passou desde a última, para não chegar ao limite da sessão."""
    global _ULTIMA_CONSULTA_YOUTUBE
    minimo, maximo = PAUSA_YOUTUBE
    if _ULTIMA_CONSULTA_YOUTUBE is not None and maximo > 0:
        alvo = random.uniform(minimo, maximo)
        falta = alvo - (time.monotonic() - _ULTIMA_CONSULTA_YOUTUBE)
        if falta > 0:
            v("Pausa", f"aguardando {falta:.1f}s antes de consultar o YouTube (pausa sorteada {alvo:.1f}s)")
            progresso.etapa(f"pausa {falta:.0f}s")
            time.sleep(falta)
        else:
            vv("Pausa", f"pausa de {alvo:.1f}s já cumprida pelo trabalho anterior; sem espera")
    _ULTIMA_CONSULTA_YOUTUBE = time.monotonic()


def executar_com_retentativas(url: str, csv_file: str, operacao):
    """Repete só falhas passageiras. Limite da sessão: espera longa (até ~1 h50
    no total) com --wait-on-limit; sem ela, para e avisa quanto esperar."""
    tentativas = 0
    while True:
        try:
            return operacao()
        except Exception as exc:
            mensagem = str(exc)
            tipo = tipo_bloqueio(mensagem)
            registrar_erro(url, mensagem, csv_file)
            if not tipo:
                dica_login(mensagem)
                return None

            v("YouTube", f"erro reconhecido como {'limite da sessão' if tipo == 'sessao' else 'falha de rede'}")
            if tipo == "sessao":
                esperas = ESPERAS_LIMITE_SESSAO
                aviso = ("O YouTube limitou esta sessão (segundo o yt-dlp, por até 1 hora). "
                         "Continuar insistindo só prolonga o bloqueio.")
            else:
                esperas = [min(ESPERA_INICIAL_SEGUNDOS * 2 ** n, ESPERA_MAXIMA_SEGUNDOS)
                           for n in range(MAX_TENTATIVAS_BLOQUEIO)]
                aviso = "Falha passageira de rede/servidor do YouTube."

            if not ESPERAR_BLOQUEIO:
                print(aviso)
                if tipo == "sessao":
                    print("Espere cerca de 1 hora e rode o mesmo comando (ou `plpython.py update`); "
                          "o progresso foi salvo. Para esperar sozinho, use --wait-on-limit.")
                else:
                    print("Rode de novo em alguns minutos, ou use --wait-on-limit para tentar sozinho.")
                raise BloqueioTemporarioYouTube(mensagem) from exc

            if tentativas >= len(esperas):
                print("O acesso continua bloqueado após as tentativas. "
                      "O processamento será interrompido; rode de novo mais tarde.")
                raise BloqueioTemporarioYouTube(mensagem) from exc

            espera = esperas[tentativas]
            tentativas += 1
            print(f"{aviso} Nova tentativa {tentativas}/{len(esperas)} em {_minutos(espera)}. "
                  "Pressione Ctrl+C para cancelar (o progresso está salvo).")
            progresso.etapa("bloqueado; tentando de novo às "
                            + time.strftime("%H:%M", time.localtime(time.time() + espera)))
            time.sleep(espera)


def criar_diretorios() -> None:
    os.makedirs(SONGS_DIR, exist_ok=True)
    os.makedirs(PLAYLISTS_DIR, exist_ok=True)


def obter_csvs() -> list[str]:
    """Lista os CSVs diretamente na pasta base, em ordem determinística."""
    if not os.path.isdir(BASE_DIR):
        return []
    return sorted(
        nome for nome in os.listdir(BASE_DIR)
        if nome.lower().endswith(".csv")
        and os.path.isfile(os.path.join(BASE_DIR, nome))
    )


def obter_chave_video(url: str) -> tuple[str, str]:
    """Extrai o ID do vídeo sem rede ou cria uma chave estável para a URL."""
    partes = urlsplit(url.strip())
    host = (partes.hostname or "").lower()
    video_id = parse_qs(partes.query).get("v", [""])[0]
    caminho = [segmento for segmento in partes.path.split("/") if segmento]
    if not video_id and host in {"youtu.be", "www.youtu.be"} and caminho:
        video_id = caminho[0]
    if not video_id and host.endswith("youtube.com"):
        for marcador in ("shorts", "embed", "live", "v"):
            if marcador in caminho:
                indice = caminho.index(marcador)
                if indice + 1 < len(caminho):
                    video_id = caminho[indice + 1]
                    break
    if re.fullmatch(r"[A-Za-z0-9_-]{6,20}", video_id or ""):
        return f"youtube:{video_id}", video_id
    url_normalizada = url.strip().split("#", 1)[0]
    return "url:" + hashlib.sha256(url_normalizada.encode("utf-8")).hexdigest(), ""


def indexar_musicas_locais() -> dict[str, str]:
    """{ID do vídeo: MP3} dos downloads anteriores (nome termina em [ID-do-YouTube].mp3)."""
    return banco.indice_de_arquivos(SONGS_DIR)


def metadados_de_arquivo_local(path: str, video_id: str, title_hint: str = "") -> dict[str, Any]:
    """Obtém tags locais se disponíveis; não consulta YouTube."""
    title = title_hint.strip() if title_hint else ""
    artistas: list[str] = []
    album = ""
    isrc = ""
    duration = 0.0
    try:
        from mutagen import File as MutagenFile

        audio = MutagenFile(path, easy=True)
        if audio:
            tags = audio.get("title", [])
            if tags:
                title = str(tags[0] if isinstance(tags, list) else tags)
            artistas = normalizar_artistas({"artists": audio.get("artist", [])})
            albums = audio.get("album", [])
            if albums:
                album = str(albums[0] if isinstance(albums, list) else albums).strip()
            duration = float(getattr(getattr(audio, "info", None), "length", 0) or 0)
            for key in ("isrc", "tsrc"):
                values = audio.get(key, [])
                if not isinstance(values, (list, tuple)):
                    values = [values]
                isrc = next((normalized for value in values
                             if (normalized := normalize_isrc(str(value)))), "")
                if isrc:
                    break
    except Exception:
        pass
    if not isrc:
        # TSRC é o frame ID3 padrão para International Standard Recording Code.
        try:
            from mutagen.id3 import ID3

            tags_id3 = ID3(path)
            for frame in tags_id3.getall("TSRC"):
                values = getattr(frame, "text", [])
                if not isinstance(values, (list, tuple)):
                    values = [values]
                isrc = next((normalized for value in values
                             if (normalized := normalize_isrc(str(value)))), "")
                if isrc:
                    break
        except Exception:
            pass
    if not title:
        stem = os.path.splitext(os.path.basename(path))[0]
        title = re.sub(rf" \[{re.escape(video_id)}\]$", "", stem)
    if not artistas:
        relativo = os.path.relpath(os.path.dirname(path), SONGS_DIR)
        nome_pasta = relativo.split(os.sep, 1)[0]
        if nome_pasta and nome_pasta != "_library":
            artistas = [nome_pasta]
        else:
            artistas = ["Artista Desconhecido"]
    local_metadata = {
        "title": title,
        "artists": list(artistas),
        "album": album,
        "isrc": isrc,
    }
    return {
        "title": title,
        "artists": artistas,
        "artist": artistas[0],
        "album": album,
        "isrc": isrc,
        "duration": duration,
        "id": video_id,
        "local_metadata": local_metadata,
    }


def meta_do_resultado_hibrido(resultado: dict[str, Any]) -> dict[str, Any]:
    """Converte o resultado do resolver para os campos usados pelo downloader."""
    campos = resultado.get("metadata") or {}
    origem = resultado.get("source_youtube") or {}
    artistas = campos.get("artists") or origem.get("artists") or []
    if isinstance(artistas, str):
        artistas = [artistas]
    artistas = [str(item).strip() for item in artistas if str(item).strip()]
    titulo = (
        campos.get("title") or origem.get("title") or campos.get("id")
        or "faixa-sem-titulo"
    )
    return {
        "title": str(titulo),
        "artists": artistas,
        "artist": artistas[0] if artistas else "",
        "duration": campos.get("duration") or origem.get("duration") or 0,
        "id": str(campos.get("id") or resultado.get("video_id") or ""),
        "album": str(campos.get("album") or ""),
        "isrc": str(campos.get("isrc") or ""),
        "uploader": str(campos.get("uploader") or origem.get("uploader") or ""),
        "thumbnail": str(campos.get("thumbnail_url") or origem.get("thumbnail_url") or ""),
        "hybrid_status": str(resultado.get("status") or NAO_CONFIRMADO),
    }


def carregar_artistas_conhecidos(conexao: sqlite3.Connection | None) -> list[str]:
    """Artistas de faixas confirmadas e do banco de artistas: os "nomes possíveis" do título
    são procurados aqui antes de ir à web."""
    if conexao is None:
        return []
    nomes: dict[str, None] = {}
    for (artistas_json,) in conexao.execute(
        "SELECT artists_json FROM music_tracks WHERE metadata_status = 'CONFIRMADO'"
    ).fetchall():
        try:
            for nome in json.loads(artistas_json or "[]"):
                if str(nome).strip():
                    nomes[str(nome).strip()] = None
        except (TypeError, ValueError):
            continue
    v("SQL", f"{len(nomes)} artistas já confirmados carregados da biblioteca")
    import banco_artistas

    if banco_artistas.anexado(conexao):
        try:
            if banco_artistas.vazio(conexao):
                novos = banco_artistas.importar_biblioteca(conexao)
                if novos:
                    v("SQL", f"banco de artistas criado com {novos} artista(s) da biblioteca")
            extras = [n for n in banco_artistas.nomes_conhecidos(conexao) if n not in nomes]
        except sqlite3.Error as exc:
            v("SQL", f"banco de artistas indisponível: {exc}")
            extras = []
        if extras:
            v("SQL", f"{len(extras)} nome(s)/variação(ões) a mais vindos do banco de artistas")
        return list(nomes) + extras
    return list(nomes)


def carregar_artistas(conexao: sqlite3.Connection | None,
                      duvidosos_extra: set[str] | None = None) -> identificar_musica.ArtistasConhecidos:
    """Lê uma vez as pastas de artista de songs/ e o banco de artistas (nome certo e variações).

    Uma única consulta ao SQL separa os artistas que só têm faixas NAO_CONFIRMADO: as pastas
    deles foram criadas por um palpite e não contam como artista. `duvidosos_extra`: o mesmo,
    vindo das tags dos MP3 (quando o banco é recriado do zero)."""
    import banco_artistas

    banco: dict[str, str] = {}
    duvidosos: set[str] = set(duvidosos_extra or ())
    if conexao is not None:
        try:
            banco = banco_artistas.mapa(conexao)
        except sqlite3.Error as exc:
            v("SQL", f"banco de artistas indisponível: {exc}")
        for nome in ARTISTAS_CONHECIDOS:  # artistas das faixas já confirmadas
            banco.setdefault(banco_artistas.chave(nome), nome)
        try:
            for (artistas_json,) in conexao.execute(
                "SELECT artists_json FROM music_tracks WHERE metadata_status = 'NAO_CONFIRMADO'"
            ):
                try:
                    principal = (json.loads(artistas_json or "[]") or [""])[0]
                except (TypeError, ValueError, IndexError):
                    continue
                if principal and banco_artistas.chave(principal) not in banco:
                    duvidosos.add(str(principal))
        except sqlite3.Error as exc:
            v("SQL", f"não foi possível ler as faixas não confirmadas: {exc}")
    return identificar_musica.ArtistasConhecidos(SONGS_DIR, banco, duvidosos)


def aprender_artistas(conexao: sqlite3.Connection | None, resultado: dict[str, Any], origem: str) -> None:
    """Artistas de uma faixa CONFIRMADA vão para o banco de artistas (as NAO_CONFIRMADO não)."""
    import banco_artistas

    if not banco_artistas.anexado(conexao) or (resultado or {}).get("status") != CONFIRMADO:
        return
    try:
        for nome in (resultado.get("metadata") or {}).get("artists") or []:
            banco_artistas.adicionar(conexao, nome, origem)
        conexao.commit()
    except sqlite3.Error as exc:
        v("SQL", f"não foi possível guardar no banco de artistas: {exc}")


def artista_confiavel(resultado: dict[str, Any] | None) -> bool:
    return bool(resultado) and resultado.get("status") == CONFIRMADO


def resolver_meta_hibrido(
    meta: dict[str, Any],
    *,
    dados_locais: dict[str, Any] | None = None,
    sem_dados_youtube: bool = False,
    estado: sqlite3.Connection | None = None,
    forcar: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Identifica o artista: código do vídeo (fonte oficial), senão os nomes possíveis do
    título/canal nas pastas e no banco de artistas (na memória), senão a busca de música +
    artista no YouTube Music, senão título + duração comparados com o vídeo."""
    global ARTISTAS
    if ARTISTAS is None:  # review/artists chamam sem passar pelo download
        ARTISTAS = carregar_artistas(estado)
    progresso.etapa("identificando o artista")
    resultado = identificar_musica.identificar(
        meta,
        cliente=YTMUSIC,
        artistas=ARTISTAS,
        dados_locais=dados_locais,
        sem_dados_youtube=sem_dados_youtube,
        forcar=forcar,
    )
    return meta_do_resultado_hibrido(resultado), resultado


CAPAS_DE_ALBUM = {"youtube_music", "cover_art_archive"}  # capas quadradas de álbum (substituem a thumbnail)


def aplicar_tags_hibridas(audio_path: str, resultado: dict[str, Any]) -> bool:
    """Grava no MP3 as tags completas (faixa, álbum, artista do álbum, ISRC), a capa do
    álbum e um marcador de status. Funciona como o Picard: TPE1 com vários
    artistas, TPE2 artista do álbum, TRCK "n/total", UFID da gravação."""
    try:
        from mutagen.id3 import (
            APIC, ID3, ID3NoHeaderError, TALB, TDRC, TIT2, TPE1, TPE2, TPOS, TPUB, TRCK, TSRC, TXXX, UFID,
        )
    except ImportError as exc:
        registrar_erro(audio_path, f"mutagen não instalado; tags não gravadas: {exc}")
        return False
    try:
        try:
            tags = ID3(audio_path)
        except ID3NoHeaderError:
            tags = ID3()
        metadata = resultado.get("metadata") or {}
        artistas = metadata.get("artists") or []
        if isinstance(artistas, str):
            artistas = [artistas]
        artistas = [str(a) for a in artistas if str(a).strip()]
        album_artistas = [str(a) for a in metadata.get("album_artists") or [] if str(a).strip()]

        def texto(frame_cls, frame_id: str, valor: Any) -> None:
            tags.delall(frame_id)
            valores = valor if isinstance(valor, list) else [valor]
            valores = [str(v) for v in valores if str(v or "").strip()]
            if valores:
                tags.add(frame_cls(encoding=3, text=valores))

        def extra(desc: str, valor: Any) -> None:
            tags.delall(f"TXXX:{desc}")
            valores = valor if isinstance(valor, list) else [valor]
            valores = [str(v) for v in valores if str(v or "").strip()]
            if valores:
                tags.add(TXXX(encoding=3, desc=desc, text=valores))

        v("Tags", f"gravando no MP3: {os.path.basename(audio_path)}")
        progresso.etapa("gravando tags e capa")
        if verbose.ativo(2):
            for rotulo, valor in (
                ("título", metadata.get("title")), ("artistas", artistas), ("álbum", metadata.get("album")),
                ("artista do álbum", album_artistas), ("data", metadata.get("date")),
                ("faixa", f"{metadata.get('track_number') or ''}/{metadata.get('track_total') or ''}"),
                ("disco", metadata.get("disc_number")), ("gravadora", metadata.get("label")),
                ("ISRC", metadata.get("isrc")), ("MusicBrainz gravação", metadata.get("musicbrainz_recording_id")),
                ("MusicBrainz álbum", metadata.get("musicbrainz_release_id")),
            ):
                if valor and valor != "/":
                    vv("Tags", f"  {rotulo}: {' & '.join(valor) if isinstance(valor, list) else valor}")
        texto(TIT2, "TIT2", metadata.get("title"))
        texto(TPE1, "TPE1", artistas)
        texto(TALB, "TALB", metadata.get("album"))
        texto(TPE2, "TPE2", " & ".join(album_artistas) if album_artistas else (artistas[0] if artistas and metadata.get("album") else ""))
        texto(TDRC, "TDRC", metadata.get("date"))
        numero, total = int(metadata.get("track_number") or 0), int(metadata.get("track_total") or 0)
        texto(TRCK, "TRCK", (f"{numero}/{total}" if total else str(numero)) if numero else "")
        disco, discos = int(metadata.get("disc_number") or 0), int(metadata.get("disc_total") or 0)
        texto(TPOS, "TPOS", (f"{disco}/{discos}" if discos else str(disco)) if disco else "")
        texto(TPUB, "TPUB", metadata.get("label"))
        texto(TSRC, "TSRC", metadata.get("isrc"))
        extra("ARTISTS", artistas if len(artistas) > 1 else "")
        extra("MusicBrainz Album Id", metadata.get("musicbrainz_release_id"))
        extra("MusicBrainz Release Group Id", metadata.get("musicbrainz_release_group_id"))
        extra("MusicBrainz Artist Id", list(metadata.get("musicbrainz_artist_ids") or []))
        tags.delall("UFID:http://musicbrainz.org")
        if metadata.get("musicbrainz_recording_id"):
            tags.add(UFID(owner="http://musicbrainz.org", data=str(metadata["musicbrainz_recording_id"]).encode()))

        # Capa: a do álbum (YouTube Music) substitui a thumbnail do vídeo;
        # sem ela, a thumbnail é recortada para ficar quadrada. O marcador evita
        # baixar/recortar de novo a cada execução.
        marcador = str(tags.get("TXXX:PLTUBE_COVER") or "")
        fonte = metadata.get("cover_source") or ""
        url = str(metadata.get("cover_url") or "")
        capa_de_album = fonte in CAPAS_DE_ALBUM
        if marcador and (marcador == url or (marcador == "thumbnail-recortada" and not capa_de_album)):
            vv("Capa", "capa já aplicada em execução anterior; nada a fazer")
        if capa_de_album and url and marcador != url:
            imagem = _baixar_capa(url)
            if imagem:
                tags.delall("APIC")
                mime = "image/png" if imagem[:4] == b"\x89PNG" else "image/jpeg"
                tags.add(APIC(encoding=3, mime=mime, type=3, desc="Cover", data=imagem))
                extra("PLTUBE_COVER", url)
                v("Capa", "capa do álbum aplicada no MP3 (substituiu a thumbnail)")
        elif fonte in {"youtube_thumbnail", "youtube_music_thumbnail"} and not marcador:
            atuais = tags.getall("APIC")
            if atuais:
                quadrada = recortar_quadrado(atuais[0].data)
                if quadrada:
                    tags.delall("APIC")
                    tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=quadrada))
                    extra("PLTUBE_COVER", "thumbnail-recortada")
                    v("Capa", "sem capa do álbum: thumbnail do vídeo recortada para quadrada")

        status = str(resultado.get("status") or NAO_CONFIRMADO)
        extra("PLTUBE_METADATA_STATUS", status)
        extra("PLTUBE_METADATA_NOTE", "Artista confirmado." if status == CONFIRMADO else
              "Artista não confirmado: confira em sql/musicas.sqlite3 (music_tracks).")
        extra("PLTUBE_METADATA_REVIEW", " | ".join(
            (resultado.get("pending_reasons") or []) + (resultado.get("observations") or [])
        ))
        # A identificação inteira (fontes, dados do vídeo, correções) também fica no MP3:
        # se o banco for apagado, `plpython.py db create` recria tudo sem consultar o YouTube.
        extra(banco.TAG_DADOS, banco.dados_para_mp3(resultado))
        for antigo in ("PLTUBE_METADATA_PROVENANCE", "PLTUBE_METADATA_CONFIDENCE"):
            tags.delall(f"TXXX:{antigo}")
        tags.save(audio_path)
        return True
    except Exception as exc:
        registrar_erro(audio_path, f"Não foi possível gravar tags do modelo híbrido: {exc}")
        return False


def normalizar_artistas(
    info: dict[str, Any], permitir_uploader: bool = True
) -> list[str]:
    """Obtém os artistas dos metadados do YouTube, preservando nomes de bandas.

    Lista (YouTube Music): cada item é um artista; só "feat." separa. Texto solto
    ("A, B & C"): passa por dividir_artistas, que conhece "Earth, Wind & Fire" e as
    duplas ("Jorge & Mateus") e os artistas já confirmados na biblioteca."""
    candidatos = info.get("artists")
    if isinstance(candidatos, str):
        candidatos = dividir_artistas(candidatos, ARTISTAS_CONHECIDOS)
    if not candidatos:
        artista = info.get("artist")
        candidatos = artista if isinstance(artista, list) else dividir_artistas(artista, ARTISTAS_CONHECIDOS)

    artistas: list[str] = []
    for candidato in candidatos:
        if isinstance(candidato, dict):
            candidato = candidato.get("name") or candidato.get("artist") or ""
        if not isinstance(candidato, str):
            continue
        # Só separa créditos explícitos de participação; não divide nomes de bandas
        # como "Earth, Wind & Fire" nem nomes próprios que contenham '&'.
        partes = re.split(r"\s+(?:feat(?:uring)?\.?|ft\.?)\s+", candidato, flags=re.I)
        for parte in partes:
            nome = parte.strip(" \t,;-")
            if nome and nome.casefold() not in {item.casefold() for item in artistas}:
                artistas.append(nome)

    if not artistas and permitir_uploader:
        for chave in ("uploader", "channel", "creator"):
            nome = info.get(chave)
            if isinstance(nome, str) and nome.strip():
                artistas.append(nome.strip())
                break
    return artistas


def extrair_metadados(url: str, csv_file: str = "") -> dict[str, Any] | None:
    if yt_dlp is None:
        registrar_erro(url, "Dependência yt-dlp não instalada", csv_file)
        print("Instale as dependências com: pip install -r requirements.txt")
        return None

    def obter_info() -> dict[str, Any]:
        logger = MeuLogger(url, csv_file)
        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "logger": logger,
            "ignoreerrors": False,
            "noplaylist": True,
            "sleep_interval_requests": PAUSA_ENTRE_REQUISICOES,
            **COOKIES_YTDLP,
        }
        if ESPERAR_BLOQUEIO:
            # Deixa o backoff do programa controlar as novas tentativas em vez
            # de repetir imediatamente dentro do yt-dlp.
            ydl_opts.update({"retries": 0, "extractor_retries": 0, "fragment_retries": 0})
        ydl_opts["verbose"] = verbose.ativo(3)
        ydl_opts["no_warnings"] = not verbose.ativo(2)  # avisos do yt-dlp a partir do -vv
        aguardar_vez_youtube()
        vv("YouTube", f"yt-dlp: extract_info (sem baixar) {url}")
        progresso.etapa("lendo metadados no YouTube")
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
        if not info:
            raise RuntimeError("yt-dlp não retornou metadados. " + " ".join(logger.errors))
        guardar_info_youtube(url, info)
        return info

    def montar_metadados() -> dict[str, Any]:
        info = obter_info()
        artistas = normalizar_artistas(info, permitir_uploader=False)
        descricao = str(info.get("description") or "")
        if verbose.ativo(2):
            vv("YouTube", f"  título do vídeo: {info.get('title')!r}")
            vv("YouTube", f"  canal: {info.get('uploader') or info.get('channel')!r} (id {info.get('channel_id')}, "
                          f"verificado: {bool(info.get('channel_is_verified'))})")
            vv("YouTube", f"  crédito do YouTube: artistas {artistas or '-'} | faixa {info.get('track') or '-'} | "
                          f"álbum {info.get('album') or '-'} | lançamento {info.get('release_date') or info.get('release_year') or '-'}")
            vv("YouTube", f"  duração {info.get('duration') or 0}s | {len(info.get('thumbnails') or [])} thumbnails | "
                          f"descrição {len(descricao)} caracteres")
            ytm = ler_descricao_youtube_music(descricao)
            if ytm:
                vv("YouTube", f"  descrição do YouTube Music: {ytm}")
            if _DESCRICAO_REUPLOAD.search(descricao):
                vv("YouTube", "  descrição tem aviso típico de re-upload")
        return {
            "title": info.get("title") or info.get("id") or "musica-sem-titulo",
            "artists": artistas,
            "artist": artistas[0] if artistas else "",
            "fonte_artistas": "youtube",
            "track": info.get("track") or "",
            "duration": info.get("duration") or 0,
            "id": str(info.get("id") or hashlib.sha1(url.encode("utf-8")).hexdigest()[:11]),
            "album": info.get("album") or info.get("release") or "",
            "isrc": info.get("isrc") or info.get("isrcs") or "",
            "uploader": info.get("uploader") or info.get("channel") or "",
            "channel_id": info.get("channel_id") or "",
            "channel_is_verified": bool(info.get("channel_is_verified")),
            "release_date": info.get("release_date") or "",
            "release_year": info.get("release_year") or "",
            # Só o que importa da descrição; o texto inteiro não vai para o banco.
            "youtube_music": ler_descricao_youtube_music(descricao),
            "descricao_reupload": bool(_DESCRICAO_REUPLOAD.search(descricao)),
            "thumbnail": info.get("thumbnail") or "",
            "thumbnails": info.get("thumbnails") or [],
        }

    try:
        return executar_com_retentativas(url, csv_file, montar_metadados)
    except BloqueioTemporarioYouTube:
        raise


def guardar_info_youtube(url: str, info: dict[str, Any]) -> None:
    """Guarda (só na memória) o que o yt-dlp leu, para o download não consultar de novo."""
    if yt_dlp is None:
        return
    try:
        INFO_YOUTUBE[url] = yt_dlp.YoutubeDL.sanitize_info(dict(info), remove_private_keys=True)
    except Exception:
        return
    while len(INFO_YOUTUBE) > MAX_INFO_YOUTUBE:
        INFO_YOUTUBE.pop(next(iter(INFO_YOUTUBE)))


def _tamanho(n: float | None) -> str:
    if not n:
        return "?"
    for unidade in ("B", "KB", "MB", "GB"):
        if n < 1024 or unidade == "GB":
            return f"{n:.0f} {unidade}" if unidade in ("B", "KB") else f"{n:.1f} {unidade}"
        n /= 1024
    return "?"


def _gancho_download(d: dict[str, Any]) -> None:
    """Progresso do download de cada música, vindo do yt-dlp (para a barra -P)."""
    if d.get("status") == "downloading":
        total = d.get("total_bytes") or d.get("total_bytes_estimate")
        baixado = d.get("downloaded_bytes") or 0
        if total:
            progresso.etapa(f"baixando {100 * baixado / total:.0f}% de {_tamanho(total)}")
        else:
            progresso.etapa(f"baixando {_tamanho(baixado)}")
    elif d.get("status") == "finished":
        progresso.etapa("download concluído")


_ETAPAS_POS = {
    "ExtractAudio": "convertendo para MP3", "EmbedThumbnail": "embutindo a thumbnail",
    "Metadata": "gravando metadados", "MoveFiles": "movendo arquivo",
}


def _gancho_pos_processamento(d: dict[str, Any]) -> None:
    if d.get("status") == "started":
        nome = str(d.get("postprocessor") or "")
        progresso.etapa(next((t for chave, t in _ETAPAS_POS.items() if chave in nome), "finalizando"))


def baixar_reaproveitando(ydl: Any, url: str) -> None:
    """Baixa usando os metadados já lidos, como o `yt-dlp --load-info-json`.

    Se os links guardados tiverem expirado, o próprio yt-dlp volta a consultar
    pela URL. Sem metadados guardados, faz o download normal.
    """
    info = INFO_YOUTUBE.pop(url, None)
    if not info:
        aguardar_vez_youtube()
        v("YouTube", "baixando pela URL (metadados não estavam guardados)")
        ydl.download([url])
        return
    v("YouTube", "baixando com os metadados já lidos (sem nova consulta ao YouTube)")
    fd, caminho = tempfile.mkstemp(prefix=".pltube-info-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as arquivo:
            json.dump(info, arquivo, ensure_ascii=False)
        ydl.download_with_info_file(caminho)
    finally:
        try:
            os.unlink(caminho)
        except OSError:
            pass


def nome_seguro(valor: str, fallback: str = "sem-nome") -> str:
    """Remove caracteres que poderiam criar caminhos inválidos ou escapar da pasta."""
    valor = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(valor))
    valor = valor.strip().strip(".")
    if valor in {"", ".", ".."}:
        return fallback
    return valor[:180]


def pasta_do_artista(artista: str) -> str:
    """Nome da pasta do artista. Se já existe uma pasta para o mesmo nome com outra
    grafia ("WHSPRS" e "Whsprs", "kennyoung" e "Kennyoung"), usa a que já existe,
    para não espalhar o mesmo artista em várias pastas."""
    nome = nome_seguro(artista, "Artista Desconhecido")
    chave = "".join(_normalizar_texto(nome).split()) if "_normalizar_texto" in globals() else ""
    if not chave or not os.path.isdir(SONGS_DIR):
        return nome
    if os.path.isdir(os.path.join(SONGS_DIR, nome)):
        return nome
    for existente in sorted(os.listdir(SONGS_DIR)):
        if existente.startswith(("_", ".")) or not os.path.isdir(os.path.join(SONGS_DIR, existente)):
            continue
        if "".join(_normalizar_texto(existente).split()) == chave:
            return existente
    return nome


def criar_link_artista(arquivo_original: str, artista: str) -> bool:
    """Cria um atalho ao MP3 físico, sem copiar os dados da música."""
    pasta_artista = os.path.join(SONGS_DIR, pasta_do_artista(artista))
    destino = os.path.join(pasta_artista, os.path.basename(arquivo_original))
    os.makedirs(pasta_artista, exist_ok=True)

    if os.path.lexists(destino):
        if os.path.realpath(destino) == os.path.realpath(arquivo_original):
            return True
        # Não apaga nem substitui arquivos que já pertencem ao usuário.
        print(f"Aviso: não criei o link; já existe um arquivo diferente em {destino}")
        return False

    alvo_relativo = os.path.relpath(arquivo_original, start=pasta_artista)
    try:
        os.symlink(alvo_relativo, destino)
        if artista.startswith("_"):
            v("Arquivo", f"atalho na pasta de conferência: {os.path.relpath(destino, SONGS_DIR)}")
        else:
            v("Arquivo", f"atalho para o artista secundário: {os.path.relpath(destino, SONGS_DIR)}")
        return True
    except OSError as exc:
        # Em sistemas sem permissão para symlinks, hard links também não duplicam
        # o conteúdo; se não forem suportados, informa a falha no log.
        try:
            os.link(arquivo_original, destino)
            return True
        except OSError as hardlink_exc:
            registrar_erro(arquivo_original, f"Falha criando link: {exc}; {hardlink_exc}")
            return False


def mover_para_artista_principal(path: str, artistas: list[str]) -> str:
    """Move um MP3 já baixado para a pasta do artista principal confirmado.

    Só mexe em arquivos que estão diretamente em <songs>/<pasta>/; nunca
    sobrescreve nada. Atalhos antigos que ficaram quebrados são removidos e os
    novos são criados depois, pelo fluxo normal.
    """
    if not path or not artistas or not os.path.isfile(path) or os.path.islink(path):
        return path
    pasta = os.path.dirname(os.path.abspath(path))
    if os.path.realpath(os.path.dirname(pasta)) != os.path.realpath(SONGS_DIR):
        return path
    destino_nome = pasta_do_artista(artistas[0])
    atual = os.path.basename(pasta)
    if atual == destino_nome or destino_nome.casefold() in {"_pendentes", "_observar", "_library"}:
        return path
    nova_pasta = os.path.join(SONGS_DIR, destino_nome)
    novo = os.path.join(nova_pasta, os.path.basename(path))
    if os.path.lexists(novo):
        if os.path.islink(novo) and os.path.realpath(novo) == os.path.realpath(path):
            os.unlink(novo)  # era só o atalho de colaborador; o arquivo real vai para lá
        else:
            return path
    try:
        os.makedirs(nova_pasta, exist_ok=True)
        shutil.move(path, novo)
    except OSError as exc:
        registrar_erro(path, f"Não foi possível mover para a pasta do artista principal: {exc}")
        return path
    nome_arquivo = os.path.basename(novo)
    for entrada in os.scandir(SONGS_DIR):
        candidato = os.path.join(entrada.path, nome_arquivo)
        if entrada.is_dir(follow_symlinks=False) and os.path.islink(candidato) and not os.path.exists(candidato):
            os.unlink(candidato)
    try:
        os.rmdir(pasta)  # só remove se ficou vazia
    except OSError:
        pass
    print(f"Movido para a pasta do artista principal: {os.path.relpath(novo, SONGS_DIR)}")
    return novo


def limpar_atalhos_conferencia(path: str) -> None:
    """Tira o atalho do MP3 das pastas _observar/_pendentes (a faixa foi conferida)."""
    if not path:
        return
    for pasta in ("_observar", "_pendentes"):
        atalho = os.path.join(SONGS_DIR, pasta, os.path.basename(path))
        if os.path.islink(atalho):
            os.unlink(atalho)
            v("Arquivo", f"atalho removido de {pasta}/ (faixa conferida)")


def _baixar_capa(url: str) -> bytes | None:
    if url in CAPAS_BAIXADAS:
        vv("Capa", "capa já baixada nesta execução (mesmo álbum)")
        return CAPAS_BAIXADAS[url]
    v("Capa", f"baixando a capa do álbum: {url}")
    dados = identificar_musica.baixar_imagem(url)
    if dados is None:
        registrar_erro(url, "Não foi possível baixar a capa do álbum")
    CAPAS_BAIXADAS[url] = dados
    if dados:
        v("Capa", f"capa baixada ({len(dados) // 1024} KB)")
    return dados


def recortar_quadrado(imagem: bytes) -> bytes | None:
    """Recorta o centro da thumbnail 16:9 do YouTube para ficar quadrada como uma capa."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not imagem:
        return None
    try:
        processo = subprocess.run(
            [ffmpeg, "-v", "error", "-i", "pipe:0",
             "-vf", "crop='if(gt(ih,iw),iw,ih)':'if(gt(iw,ih),ih,iw)'",
             "-frames:v", "1", "-f", "image2pipe", "-c:v", "mjpeg", "-q:v", "2", "pipe:1"],
            input=imagem, capture_output=True, timeout=60, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    saida = processo.stdout
    vv("Capa", f"thumbnail recortada: {len(imagem) // 1024} KB → {len(saida) // 1024} KB "
               f"(ffmpeg código {processo.returncode})")
    return saida if processo.returncode == 0 and saida[:3] == b"\xff\xd8\xff" else None


def baixar_musica(
    url: str,
    artist: str | list[str],
    title: str,
    video_id: str = "",
    csv_file: str = "",
    hybrid_result: dict[str, Any] | None = None,
) -> str | None:
    """Salva no artista principal e cria links de revisão/colaboradores conforme o caso."""
    if yt_dlp is None:
        registrar_erro(url, "Dependência yt-dlp não instalada", csv_file)
        print("Instale as dependências com: pip install -r requirements.txt")
        return None

    artists = artist if isinstance(artist, list) else [artist]
    artists = [nome.strip() for nome in artists if isinstance(nome, str) and nome.strip()]
    if not artists:
        artists = ["Artista Desconhecido"]
    artists = list(dict.fromkeys(artists))

    safe_title = nome_seguro(title)
    safe_id = nome_seguro(video_id, "sem-id") if video_id else "sem-id"
    filename = f"{safe_title} [{safe_id}].mp3"

    # O primeiro artista define a pasta, confirmado ou não.
    artista_principal = pasta_do_artista(artists[0])
    if artista_principal.casefold() in {"_pendentes", "_observar", "_library"}:
        artista_principal = "Artista Desconhecido"
    pasta_download = os.path.join(SONGS_DIR, artista_principal)
    os.makedirs(pasta_download, exist_ok=True)

    filepath_mp3 = os.path.join(pasta_download, filename)
    if not os.path.isfile(filepath_mp3):
        if os.path.lexists(filepath_mp3):
            registrar_erro(url, f"O caminho de destino não é um arquivo regular: {filepath_mp3}", csv_file)
            return None

        output_template = os.path.join(pasta_download, f"{safe_title} [{safe_id}].%(ext)s")
        def download_once() -> bool:
            logger = MeuLogger(url, csv_file)
            ydl_opts = {
                "format": "bestaudio/best",
                "writethumbnail": True,
                "outtmpl": output_template,
                "noplaylist": True,
                "logger": logger,
                "ignoreerrors": False,
                "postprocessors": [
                    {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "320"},
                    {"key": "EmbedThumbnail"},
                    {"key": "FFmpegMetadata"},
                ],
            }
            ydl_opts["sleep_interval_requests"] = PAUSA_ENTRE_REQUISICOES
            ydl_opts["progress_hooks"] = [_gancho_download]
            ydl_opts["postprocessor_hooks"] = [_gancho_pos_processamento]
            ydl_opts["verbose"] = verbose.ativo(3)
            ydl_opts["no_warnings"] = not verbose.ativo(2)
            ydl_opts.update(COOKIES_YTDLP)
            if ESPERAR_BLOQUEIO:
                ydl_opts.update({"retries": 0, "extractor_retries": 0, "fragment_retries": 0})
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                baixar_reaproveitando(ydl, url)
            if not os.path.isfile(filepath_mp3):
                raise RuntimeError(
                    "O download não produziu o arquivo esperado. " + " ".join(logger.errors)
                )
            return True

        try:
            executar_com_retentativas(url, csv_file, download_once)
        except BloqueioTemporarioYouTube:
            raise

        if not os.path.isfile(filepath_mp3):
            return None

    if hybrid_result:
        aplicar_tags_hibridas(filepath_mp3, hybrid_result)
    if ARTIST_LINKS:
        for nome in artists:
            criar_link_artista(filepath_mp3, nome)
    return filepath_mp3


def meta_do_youtube_salvo(meta: dict[str, Any], resultado: dict[str, Any]) -> dict[str, Any]:
    """Para identificar de novo sem consultar o YouTube: os dados do vídeo guardados no banco
    (título do vídeo, canal, créditos) no lugar do título/artista já resolvidos."""
    yt = (resultado or {}).get("source_youtube") or {}
    if not (yt.get("video_title") or yt.get("uploader")):
        return meta
    return {
        **meta, "title": yt.get("video_title") or yt.get("title") or meta.get("title"),
        "track": yt.get("track") or "", "artists": list(yt.get("artists") or []),
        "fonte_artistas": yt.get("fonte_artistas") or "youtube", "album": yt.get("album") or "",
        "isrc": yt.get("isrc") or "", "uploader": yt.get("uploader") or "",
        "duration": yt.get("duration") or meta.get("duration") or 0, "thumbnails": yt.get("thumbnails") or [],
        "channel_id": yt.get("channel_id") or "", "channel_is_verified": bool(yt.get("channel_verified")),
        "release_date": yt.get("release_date") or "", "youtube_music": yt.get("youtube_music") or {},
        "descricao_reupload": bool(yt.get("descricao_reupload")),
    }


def meta_do_registro(registro: dict[str, Any]) -> dict[str, Any]:
    artistas = registro.get("artists") or ["Artista Desconhecido"]
    return {
        "title": registro.get("title") or "Faixa sem título",
        "artists": artistas,
        "artist": artistas[0],
        "duration": registro.get("duration") or 0,
        "id": registro.get("video_id") or "",
        "fonte_artistas": "cache",
    }


def contar_linhas_csv(csv_file: str) -> int:
    """Quantos vídeos (linhas sem o cabeçalho) o CSV tem; usado no total da barra."""
    caminho = csv_file if os.path.isabs(csv_file) else os.path.join(BASE_DIR, csv_file)
    try:
        with open(caminho, "r", encoding="utf-8-sig", newline="") as arquivo:
            return max(0, sum(1 for linha in csv.reader(arquivo) if linha) - 1)
    except OSError:
        return 0


def processar_csv(csv_file: str, append: bool = False, **opcoes: Any) -> bool:
    """Processa ou retoma um CSV, avisando a barra de progresso (-P) do início e do fim."""
    progresso.iniciar_csv(os.path.basename(csv_file))
    continuar = _processar_csv(csv_file, append, **opcoes)
    if continuar:
        progresso.fim_csv(contar_linhas_csv(csv_file))
    return continuar


def _processar_csv(
    csv_file: str,
    append: bool = False,
    *,
    estado: sqlite3.Connection | None = None,
    reprocess: bool = False,
    indice_local: dict[str, str] | None = None,
) -> bool:
    """Processa ou retoma um CSV; o estado opcional evita consultas repetidas ao YouTube."""
    csv_path = os.path.abspath(csv_file if os.path.isabs(csv_file) else os.path.join(BASE_DIR, csv_file))
    if not os.path.isfile(csv_path):
        registrar_erro(csv_path, "Arquivo CSV não encontrado", csv_file)
        print(f"CSV não encontrado: {csv_path}")
        return True

    playlist_name = os.path.splitext(os.path.basename(csv_file))[0]
    m3u_path = os.path.join(PLAYLISTS_DIR, f"{playlist_name}.m3u")
    playlist_entries: list[tuple[str, str, int | float, str]] = []
    assinatura = banco.assinatura_csv(csv_path) if estado is not None else ""
    start_row = 0
    playlist_id = 0

    if estado is not None:
        # O banco guarda o caminho do CSV e o da M3U (não só o nome da playlist).
        playlist = banco.playlist_do_csv(estado, csv_path, assinatura, m3u_path, M3U_EXPLICITA)
        playlist_id, m3u_path = playlist["id"], playlist["m3u"]
        if reprocess or playlist["signature"] != assinatura:
            banco.limpar_itens(estado, playlist_id)
            banco.salvar_progresso(estado, playlist_id, assinatura, 0, False, 0)
            start_row = 0
        else:
            start_row = playlist["next_row"]
            if playlist["complete"]:
                itens_salvos = banco.itens_da_playlist(estado, playlist_id)
                precisa_resolver_hibrido = banco.falta_identificar(estado, playlist_id)
                if (
                    all(os.path.isfile(item[3]) for item in itens_salvos)
                    and not precisa_resolver_hibrido
                ):
                    print(f"CSV já concluído; usando cache local sem reler: {csv_file}")
                    m3u.escrever_playlist(m3u_path, itens_salvos, append)
                    return True
                if precisa_resolver_hibrido:
                    print(f"Identificando o artista de itens já baixados de {csv_file}")
                    start_row = 0
                else:
                    print(f"Um arquivo do cache não existe; retomando o CSV: {csv_file}")
                    banco.limpar_itens(estado, playlist_id)
                    banco.salvar_progresso(estado, playlist_id, assinatura, 0, False, 0)
                    start_row = 0

    try:
        with open(csv_path, "r", encoding="utf-8-sig", newline="") as arquivo:
            reader = csv.reader(arquivo)
            next(reader, None)
            total_rows = 0
            bloqueado = False
            for row_index, row in enumerate(reader):
                total_rows = row_index + 1
                progresso.linha(row_index, row[1] if len(row) > 2 else "")
                if row_index < start_row:
                    continue  # Já foi checkpointado: não consultar yt-dlp de novo.

                numero_linha = row_index + 2
                video_key = ""
                url = ""
                meta: dict[str, Any] | None = None
                dados_locais: dict[str, Any] | None = None
                sem_dados_youtube = False
                music_path: str | None = None
                hybrid_result: dict[str, Any] | None = None

                if not row or not (-len(row) <= ROW < len(row)):
                    registrar_erro("", f"Coluna {ROW} ausente na linha {numero_linha}", csv_file)
                else:
                    url = row[ROW].strip()
                    if url.lower().startswith(("http://", "https://")):
                        video_key, video_id = obter_chave_video(url)
                        registro = banco.ler_faixa(estado, video_key) if estado is not None else None
                        if estado is not None and registro is None:
                            local = (indice_local or {}).get(video_id, "")
                            if local and os.path.isfile(local) and restaurar_do_mp3(estado, video_key, url, local):
                                # Banco recriado: a identificação guardada no próprio MP3 volta sem internet.
                                registro = banco.ler_faixa(estado, video_key)
                            else:
                                banco.registrar_download(estado, video_key, url, banco.PENDENTE, video_id=video_id)
                                estado.commit()

                        if registro and registro["download_status"] == banco.ERRO and not reprocess:
                            print(f"Falha já registrada localmente; ignorando sem nova consulta: {url}")
                        else:
                            if (
                                registro
                                and registro["download_status"] == banco.CONCLUIDO
                                and registro["audio_path"]
                                and os.path.isfile(registro["audio_path"])
                            ):
                                meta = meta_do_registro(registro)
                                music_path = registro["audio_path"]
                                dados_locais = metadados_de_arquivo_local(
                                    music_path, video_id
                                ).get("local_metadata")
                                resolucao_salva = (
                                    banco.carregar_resolucao(estado, video_key)
                                    if estado is not None else None
                                )
                                precisa_youtube = reprocess and not (
                                    resolucao_salva and (
                                        resolucao_salva["result"].get("status") not in STATUS_REVISAO
                                        or (resolucao_salva["result"].get("manual_review") or {}).get("fields")
                                        or (resolucao_salva["result"].get("source_youtube") or {}).get("uploader")
                                    )
                                )
                                if precisa_youtube:
                                    # Downloads antigos não guardaram canal/descrição; para
                                    # identificar melhor, consulta só os metadados (sem baixar).
                                    print(f"Consultando metadados para identificar melhor: {url}")
                                    try:
                                        novo = extrair_metadados(url, csv_file)
                                    except BloqueioTemporarioYouTube:
                                        print("Interrompendo esta playlist para evitar novas requisições durante o bloqueio.")
                                        bloqueado = True
                                        break
                                    if novo:
                                        meta = novo
                                else:
                                    print(f"Já está baixada; reutilizando sem acessar o YouTube: {url}")
                            elif video_id and indice_local and os.path.isfile(indice_local.get(video_id, "")):
                                music_path = indice_local[video_id]
                                meta = metadados_de_arquivo_local(
                                    music_path, video_id, row[1] if len(row) > 1 else ""
                                )
                                dados_locais = meta.get("local_metadata")
                                sem_dados_youtube = True
                                if estado is not None:
                                    banco.registrar_download(
                                        estado, video_key, url, banco.CONCLUIDO,
                                        video_id=video_id, path=music_path, meta=meta,
                                    )
                            else:
                                if registro and registro.get("title"):
                                    meta = meta_do_registro(registro)
                                else:
                                    print(f"Consultando metadados: {url}")
                                    try:
                                        meta = extrair_metadados(url, csv_file)
                                    except BloqueioTemporarioYouTube:
                                        print("Interrompendo esta playlist para evitar novas requisições durante o bloqueio.")
                                        bloqueado = True
                                        break
                                    if meta and estado is not None:
                                        banco.registrar_download(
                                            estado, video_key, url, banco.METADADOS,
                                            video_id=meta.get("id") or video_id, meta=meta,
                                        )
                                        estado.commit()
                                    elif estado is not None:
                                        banco.registrar_download(
                                            estado, video_key, url, banco.ERRO, video_id=video_id,
                                            error="Não foi possível obter os metadados",
                                        )

                            if meta:
                                salvo_hibrido = (
                                    banco.carregar_resolucao(estado, video_key)
                                    if estado is not None else None
                                )
                                tentar_novamente = bool(
                                    salvo_hibrido and reprocess
                                    and salvo_hibrido["result"].get("status") in STATUS_REVISAO
                                    and not (salvo_hibrido["result"].get("manual_review") or {}).get("fields")
                                )
                                if salvo_hibrido and not tentar_novamente:
                                    hybrid_result = salvo_hibrido["result"]
                                    meta = meta_do_resultado_hibrido(hybrid_result)
                                    caminho_salvo = salvo_hibrido.get("audio_path")
                                    if (
                                        not music_path and caminho_salvo
                                        and os.path.isfile(caminho_salvo)
                                    ):
                                        music_path = caminho_salvo
                                else:
                                    if music_path and not dados_locais:
                                        dados_locais = metadados_de_arquivo_local(
                                            music_path, video_id
                                        ).get("local_metadata")
                                    if salvo_hibrido and meta.get("fonte_artistas") == "cache":
                                        meta = meta_do_youtube_salvo(meta, salvo_hibrido["result"])
                                    meta, hybrid_result = resolver_meta_hibrido(
                                        meta,
                                        dados_locais=dados_locais,
                                        sem_dados_youtube=sem_dados_youtube,
                                        estado=estado,
                                    )
                                    if hybrid_result.get("status") == CONFIRMADO:
                                        for nome in meta.get("artists") or []:
                                            if nome not in ARTISTAS_CONHECIDOS:
                                                ARTISTAS_CONHECIDOS.append(nome)
                                            if ARTISTAS is not None:
                                                ARTISTAS.aprender(nome)
                                        aprender_artistas(estado, hybrid_result, "download")
                                    if estado is not None:
                                        banco.salvar_resolucao(estado, video_key, hybrid_result)
                                        if hybrid_result.get("status") == NAO_CONFIRMADO \
                                                and video_key not in FAIXAS_PARA_PERGUNTAR:
                                            FAIXAS_PARA_PERGUNTAR.append(video_key)

                            if meta and music_path and hybrid_result:
                                if artista_confiavel(hybrid_result):
                                    novo_caminho = mover_para_artista_principal(
                                        music_path, meta.get("artists") or []
                                    )
                                    if novo_caminho != music_path and estado is not None:
                                        registrar_movimento(estado, video_key, music_path, novo_caminho)
                                    music_path = novo_caminho
                                aplicar_tags_hibridas(music_path, hybrid_result)

                            if (
                                meta and hybrid_result
                                and estado is not None and not music_path
                            ):
                                banco.registrar_download(
                                    estado, video_key, url, banco.METADADOS,
                                    video_id=meta.get("id") or video_id,
                                )
                                estado.commit()

                            if meta and not music_path:
                                try:
                                    if estado is not None:
                                        banco.registrar_download(
                                            estado, video_key, url, banco.BAIXANDO,
                                            video_id=meta.get("id") or video_id,
                                        )
                                        estado.commit()
                                    music_path = baixar_musica(
                                        url, meta["artists"], meta["title"], meta["id"],
                                        csv_file, hybrid_result=hybrid_result,
                                    )
                                except BloqueioTemporarioYouTube:
                                    print("Interrompendo esta playlist para evitar novas requisições durante o bloqueio.")
                                    bloqueado = True
                                    break

                            if music_path and estado is not None and meta:
                                # Inclui também a reutilização de um MP3 local que já existia.
                                banco.registrar_download(
                                    estado, video_key, url, banco.CONCLUIDO,
                                    video_id=meta.get("id") or video_id, path=music_path,
                                )
                                if hybrid_result:
                                    banco.salvar_resolucao(
                                        estado, video_key, hybrid_result, music_path
                                    )
                            elif not music_path and estado is not None and meta:
                                banco.registrar_download(
                                    estado, video_key, url, banco.ERRO,
                                    video_id=meta.get("id") or video_id,
                                    error="Não foi possível baixar o áudio",
                                )

                        if music_path and meta and ARTIST_LINKS:
                            for artista in meta["artists"]:
                                criar_link_artista(music_path, artista)
                        if music_path and meta and estado is not None:
                            banco.salvar_item(estado, playlist_id, row_index, video_key)

                if estado is not None:
                    banco.salvar_progresso(estado, playlist_id, assinatura, row_index + 1, False, total_rows)
                if estado is None and music_path and meta:
                    playlist_entries.append(
                        (meta["title"], ", ".join(meta["artists"]), meta["duration"], music_path)
                    )

            if estado is not None and not bloqueado:
                banco.salvar_progresso(estado, playlist_id, assinatura, total_rows, True, total_rows)
    except (OSError, csv.Error, sqlite3.Error) as exc:
        registrar_erro(csv_path, str(exc), csv_file)
        print(f"Falha lendo/processando {csv_path}: {exc}")
        return True

    if estado is not None:
        playlist_entries = banco.itens_da_playlist(estado, playlist_id)
    m3u.escrever_playlist(m3u_path, playlist_entries, append)
    return not bloqueado


def restaurar_do_mp3(estado: sqlite3.Connection, video_key: str, url: str, caminho: str,
                     resultado: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Banco apagado/recriado: a identificação guardada no próprio MP3 (tag PLTUBE_DADOS)
    volta para o banco sem consultar o YouTube nem o YouTube Music."""
    if resultado is None:
        resultado, _ = banco.ler_tags_pltube(caminho)
    video_id = video_key.partition(":")[2]
    if not resultado or str(resultado.get("video_id") or (resultado.get("metadata") or {}).get("id") or "") != video_id:
        return None
    banco.registrar_download(estado, video_key, url, banco.CONCLUIDO, video_id=video_id, path=caminho)
    banco.salvar_resolucao(estado, video_key, resultado, caminho)
    v("SQL", f"{video_key}: identificação recuperada do próprio MP3 (sem internet)")
    return resultado


def restaurar_faixa_local(estado: sqlite3.Connection, video_key: str, url: str, caminho: str) -> dict[str, Any]:
    """MP3 sem os dados guardados: identifica pelas tags e pela pasta, sem internet."""
    video_id = video_key.partition(":")[2]
    meta = metadados_de_arquivo_local(caminho, video_id)
    banco.registrar_download(estado, video_key, url, banco.CONCLUIDO, video_id=video_id, path=caminho, meta=meta)
    _, resultado = resolver_meta_hibrido(meta, dados_locais=meta.get("local_metadata"),
                                         sem_dados_youtube=True, estado=estado)
    if resultado.get("status") == CONFIRMADO:
        aprender_artistas(estado, resultado, "download")
    banco.salvar_resolucao(estado, video_key, resultado, caminho)
    return resultado


def registrar_movimento(estado: sqlite3.Connection, video_key: str, antigo: str, novo: str,
                        extinf: str | None = None) -> dict[str, int]:
    """O MP3 mudou de lugar: o caminho muda num lugar só do banco e, nas M3Us, só a linha
    desta música (a ordem e o resto ficam como estão)."""
    banco.mudar_caminho(estado, video_key, novo)
    estado.commit()
    return m3u.trocar(m3u.arquivos(banco.pastas_m3u(estado, [PLAYLISTS_DIR])),
                      {m3u.chave(antigo): (novo, extinf)})


def perguntar_faltando(estado: sqlite3.Connection, args: argparse.Namespace) -> None:
    """download --ask: no fim, pergunta o artista/título das faixas desta execução que
    ficaram NAO_CONFIRMADO."""
    if not FAIXAS_PARA_PERGUNTAR:
        return
    chaves = {
        k for k in FAIXAS_PARA_PERGUNTAR
        if (estado.execute("SELECT metadata_status FROM music_tracks WHERE video_key = ?", (k,))
            .fetchone() or [""])[0] == NAO_CONFIRMADO
    }
    if not chaves:
        return
    if not sys.stdin.isatty():
        print(f"{len(chaves)} faixa(s) desta execução precisam dos seus dados; fora de um terminal não dá "
              "para perguntar. Rode: plpython.py review --answer")
        return
    from comandos import review

    print(f"\n{len(chaves)} faixa(s) desta execução ficaram com o artista não confirmado. "
          "Corrija o que estiver errado; :s pula a faixa, :q termina.\n")
    opcoes = review.criar_parser().parse_args([])
    opcoes.responder = True
    opcoes.chaves = chaves
    opcoes.songs_dir, opcoes.playlist_dir = SONGS_DIR, PLAYLISTS_DIR
    opcoes.ignorar = list(getattr(args, "ignorar", None) or [])
    opcoes.verbose = getattr(args, "verbose", 0)
    review.responder(estado, opcoes)


def abrir_banco(args: argparse.Namespace) -> sqlite3.Connection:
    """Abre sql/biblioteca.sqlite3 (convertendo os bancos antigos na primeira vez)."""
    caminho = getattr(args, "db", None) or banco.ARQUIVO_PADRAO
    if not os.path.isabs(caminho):
        caminho = os.path.join(WORK_DIR, caminho)
    legado = getattr(args, "legacy_state_file", "") or ""
    if legado and not os.path.isabs(legado):
        # O banco antigo costumava ficar junto dos CSVs; procura nos dois lugares.
        candidatos = [os.path.join(WORK_DIR, legado), os.path.join(BASE_DIR, legado)]
        legado = next((c for c in candidatos if os.path.isfile(c)), candidatos[0])
    antigos = [os.path.join(WORK_DIR, c) if c and not os.path.isabs(c) else (c or "")
               for c in (getattr(args, "downloads_db", None), getattr(args, "metadata_db", None))]
    return banco.abrir(caminho, artistas_db=ARTISTAS_DB, antigos=antigos, legado=legado, pasta_csvs=BASE_DIR)


def executar(args: argparse.Namespace) -> int:
    """Executa o downloader a partir de argumentos já interpretados (usado por plpython.py)."""
    global YTMUSIC, ARTISTAS, SONGS_DIR, PLAYLISTS_DIR
    verificar_diretorios(args)

    if args.lista:
        csvs = [args.lista] if isinstance(args.lista, str) else list(args.lista)
    else:
        csvs = obter_csvs()

    if not csvs:
        print(f"Nenhum arquivo .csv encontrado em: {BASE_DIR}")
        return 0

    try:
        estado = abrir_banco(args)
    except (sqlite3.Error, OSError, ValueError, RuntimeError) as exc:
        print(f"Não foi possível abrir o banco: {exc}")
        return 1
    # Pastas: a da opção (-s/-p), senão a guardada no banco, senão ./songs e ./playlists.
    SONGS_DIR = banco.escolher_pasta(estado, "musicas", args.songs_dir, os.path.join(WORK_DIR, "songs"))
    PLAYLISTS_DIR = banco.escolher_pasta(estado, "playlists", args.playlist_dir, os.path.join(WORK_DIR, "playlists"))
    indice_local = indexar_musicas_locais()
    # MP3 que mudaram de lugar por fora (pasta renomeada, songs1 → songs): acerta banco e M3Us.
    reparo = banco.reparar_caminhos(estado, SONGS_DIR, banco.pastas_m3u(estado, [PLAYLISTS_DIR]), indice=indice_local)
    if reparo["banco"]:
        print(banco.texto_do_reparo(reparo))
    aviso = "" if args.songs_dir else banco.biblioteca_sumiu(estado, SONGS_DIR)
    if aviso:
        # Pasta renomeada/movida por fora ou disco externo desconectado: baixar agora
        # refaria todos os downloads. Para e explica em vez de baixar.
        print(aviso)
        estado.close()
        return 1
    criar_diretorios()
    YTMUSIC = identificar_musica.ClienteYTMusic()

    if COOKIES_YTDLP:
        origem = COOKIES_YTDLP.get("cookiefile") or "navegador " + COOKIES_YTDLP["cookiesfrombrowser"][0]
        print(f"Usando a conta do Google ({origem}). Limite maior (~2000 vídeos/h), mas o YouTube "
              "pode bloquear a conta por uso automatizado: use com moderação.")
    # Memória da biblioteca: artistas já confirmados ajudam a identificar os próximos.
    ARTISTAS_CONHECIDOS[:] = carregar_artistas_conhecidos(estado)
    ARTISTAS = carregar_artistas(estado)
    CAPAS_BAIXADAS.clear()
    FAIXAS_PARA_PERGUNTAR.clear()
    if getattr(args, "progresso", False):
        progresso.iniciar(sum(contar_linhas_csv(c) for c in csvs))
    try:
        for csv_file in csvs:
            print(f"Processando arquivo: {csv_file}")
            continuar = processar_csv(
                csv_file,
                append=args.append,
                estado=estado,
                reprocess=args.reprocess,
                indice_local=indice_local,
            )
            if not continuar:
                print("Processamento interrompido por bloqueio temporário; nenhum outro CSV será consultado agora.")
                break
        if getattr(args, "perguntar", False):
            progresso.encerrar()
            perguntar_faltando(estado, args)
    except KeyboardInterrupt:
        progresso.encerrar()
        print("\nInterrompido. O progresso confirmado foi salvo; execute o mesmo comando para retomar.")
        return 130
    finally:
        progresso.encerrar()
        try:
            total_pendentes = estado.execute(
                "SELECT COUNT(*) FROM music_tracks WHERE metadata_status = 'NAO_CONFIRMADO'"
            ).fetchone()[0]
            if total_pendentes:
                arquivo = os.path.relpath(next(l[2] for l in estado.execute("PRAGMA database_list") if l[1] == "main"))
                print(f"{total_pendentes} faixa(s) com artista NAO_CONFIRMADO: confira com plpython.py review "
                      f"ou em {arquivo} (tabela music_tracks) e troque para CONFIRMADO")
        except sqlite3.Error as exc:
            print(f"Não foi possível contar as faixas para conferir: {exc}")
        estado.close()
    return 0
