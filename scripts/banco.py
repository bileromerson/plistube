"""Banco da biblioteca: sql/biblioteca.sqlite3 (um arquivo só, cada dado guardado uma vez).

  music_tracks        uma linha por música (vídeo): link, situação do download, caminho do
                      MP3, título, artistas, álbum, ISRC, status da conferência e a
                      identificação completa (result_json, uma cópia só).
  playlists           uma linha por playlist: nome, caminho do CSV, caminho da M3U e o
                      progresso do CSV (para retomar de onde parou).
  playlist_items      só a ligação playlist → música, na ordem do CSV. Título, artista e
                      caminho vêm de music_tracks (sem cópia).
  correcoes_artistas  correções de artista feitas no review (valem para outras faixas).
  info                versão do banco, pastas da biblioteca e de onde ele foi convertido.

Os caminhos ficam relativos à pasta do banco (sql/): mover a pasta inteira do projeto não
quebra nada. O banco de artistas continua em outro arquivo (artistas.sqlite3), anexado
como `artistas`, para poder ser copiado para outra biblioteca.

Antes (até a versão 2) os mesmos dados ficavam em 9 tabelas de 2 arquivos: o caminho do
MP3 em 4 lugares, a identificação inteira em 2 e a lista de ~40 miniaturas do vídeo em 5.
Os bancos antigos são convertidos sozinhos na primeira vez, sem internet e sem baixar nada
de novo; os arquivos antigos ficam guardados em sql/backup/.

A identificação de cada música também vai para dentro do próprio MP3 (tag PLTUBE_DADOS).
Assim o banco pode ser apagado e recriado do zero (`plpython.py db create`) sem consultar
o YouTube de novo.
"""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
import urllib.request
from collections import Counter
from typing import Any, Callable, Iterable

import m3u

ARQUIVO_PADRAO = os.path.join("sql", "biblioteca.sqlite3")
VERSAO = 3

CONFIRMADO = "CONFIRMADO"
NAO_CONFIRMADO = "NAO_CONFIRMADO"
# Situação do download de cada música.
PENDENTE, METADADOS, BAIXANDO, CONCLUIDO, ERRO = "PENDENTE", "METADADOS", "BAIXANDO", "CONCLUIDO", "ERRO"
# Status de versões antigas → status de hoje.
STATUS_ANTIGOS = {"RESOLVIDO": CONFIRMADO, "OBSERVAR": NAO_CONFIRMADO, "PENDENTE": NAO_CONFIRMADO,
                  "NAO_VALIDADO": NAO_CONFIRMADO, "PROVISORIO": NAO_CONFIRMADO}
TAG_DADOS = "PLTUBE_DADOS"  # tag do MP3 com a identificação (para recriar o banco sem internet)
PASTAS = ("musicas", "playlists")  # pastas da biblioteca guardadas em `info`

ESQUEMA = """
CREATE TABLE IF NOT EXISTS music_tracks (
    video_key TEXT PRIMARY KEY,                       -- youtube:<ID do vídeo>
    video_id TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL DEFAULT '',              -- link do vídeo
    download_status TEXT NOT NULL DEFAULT 'PENDENTE', -- PENDENTE, METADADOS, BAIXANDO, CONCLUIDO, ERRO
    attempts INTEGER NOT NULL DEFAULT 0,              -- tentativas de download
    error TEXT NOT NULL DEFAULT '',
    audio_path TEXT NOT NULL DEFAULT '',              -- MP3, relativo à pasta do banco
    title TEXT NOT NULL DEFAULT '',
    artists_json TEXT NOT NULL DEFAULT '[]',          -- ["Artista principal", "Outro"]
    album TEXT NOT NULL DEFAULT '',
    isrc TEXT NOT NULL DEFAULT '',
    duration REAL NOT NULL DEFAULT 0,
    metadata_status TEXT NOT NULL DEFAULT '',         -- CONFIRMADO, NAO_CONFIRMADO ('' = ainda não identificada)
    review_note TEXT NOT NULL DEFAULT '',             -- o que conferir
    result_json TEXT NOT NULL DEFAULT '',             -- identificação completa: fontes, motivos, dados do vídeo
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS music_tracks_video_id ON music_tracks(video_id);
CREATE INDEX IF NOT EXISTS music_tracks_status ON music_tracks(metadata_status);

CREATE TABLE IF NOT EXISTS playlists (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'csv',               -- csv (YouTube) ou spotify
    source_id TEXT NOT NULL DEFAULT '',               -- ID da playlist no Spotify
    csv_path TEXT NOT NULL DEFAULT '',                -- CSV, relativo à pasta do banco
    m3u_path TEXT NOT NULL DEFAULT '',                -- M3U, relativo à pasta do banco
    csv_signature TEXT NOT NULL DEFAULT '',           -- tamanho:data do CSV (percebe se mudou)
    next_row INTEGER NOT NULL DEFAULT 0,              -- próxima linha do CSV a processar
    complete INTEGER NOT NULL DEFAULT 0,
    total_rows INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE UNIQUE INDEX IF NOT EXISTS playlists_csv ON playlists(csv_path) WHERE csv_path != '';

CREATE TABLE IF NOT EXISTS playlist_items (
    playlist_id INTEGER NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,                        -- linha do CSV (0 = a primeira música)
    video_key TEXT NOT NULL REFERENCES music_tracks(video_key),
    PRIMARY KEY (playlist_id, position)
);
CREATE INDEX IF NOT EXISTS playlist_items_video ON playlist_items(video_key);

CREATE TABLE IF NOT EXISTS correcoes_artistas (
    chave TEXT NOT NULL,
    de_json TEXT NOT NULL,
    para_json TEXT NOT NULL,
    video_key TEXT NOT NULL,
    canal TEXT NOT NULL DEFAULT '',
    criada_em TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (chave, video_key)
);

CREATE TABLE IF NOT EXISTS info (
    chave TEXT PRIMARY KEY,
    valor TEXT NOT NULL DEFAULT ''
);
"""

_ULTIMO_STATUS: dict[str, str] = {}  # só para o -vv não repetir a mesma linha


def _v(nivel: int, area: str, texto: str) -> None:
    try:
        import verbose

        (verbose.v if nivel == 1 else verbose.vv)(area, texto)
    except ImportError:  # pragma: no cover - verbose sempre existe no programa
        pass


# --------------------------------------------------------------------------- caminhos

def pasta(conexao: sqlite3.Connection) -> str:
    """Pasta do arquivo do banco (os caminhos guardados são relativos a ela)."""
    for _, nome, arquivo in conexao.execute("PRAGMA database_list"):
        if nome == "main":
            return os.path.dirname(os.path.abspath(arquivo)) if arquivo else os.getcwd()
    return os.getcwd()


def relativo(conexao: sqlite3.Connection, caminho: str) -> str:
    """Caminho guardado no banco: relativo à pasta do banco e com "/" (vale no Windows,
    no Linux e no Mac, então o banco pode ir para outro computador)."""
    if not caminho:
        return ""
    try:
        return os.path.relpath(os.path.abspath(caminho), start=pasta(conexao)).replace(os.sep, "/")
    except ValueError:  # outro disco no Windows
        return os.path.abspath(caminho)


def absoluto(conexao: sqlite3.Connection, caminho: str) -> str:
    if not caminho:
        return ""
    if os.sep == "/":
        caminho = caminho.replace("\\", "/")  # banco feito no Windows
    if os.path.isabs(caminho):
        return os.path.normpath(caminho)
    return os.path.normpath(os.path.join(pasta(conexao), caminho))


def dentro(caminho: str, raiz: str) -> bool:
    """O caminho é a própria raiz ou está dentro dela."""
    c, r = m3u.chave(caminho), m3u.chave(raiz).rstrip(os.sep)
    return c == r or c.startswith(r + os.sep)


def traduzir(caminho: str, origem: str, destino: str) -> str | None:
    """Caminho dentro de `origem` → o mesmo caminho dentro de `destino` (None se está fora)."""
    if not caminho or not dentro(caminho, origem):
        return None
    resto = os.path.relpath(os.path.abspath(caminho), os.path.abspath(origem))
    return os.path.normpath(os.path.join(os.path.abspath(destino), resto))


def assinatura_csv(caminho: str) -> str:
    """Assinatura barata (tamanho:data). Renomear não muda; editar muda."""
    info = os.stat(caminho)
    return f"{info.st_size}:{info.st_mtime_ns}"


_ID_ARQUIVO = re.compile(r" \[([A-Za-z0-9_-]{6,20})\]\.mp3$", re.IGNORECASE)


def indice_de_arquivos(pasta_musicas: str) -> dict[str, str]:
    """{ID do vídeo: MP3} dos arquivos "Nome [ID].mp3" da pasta de músicas (sem atalhos)."""
    encontrados: dict[str, str] = {}
    if not pasta_musicas or not os.path.isdir(pasta_musicas):
        return encontrados
    arquivos = []
    for raiz, subpastas, nomes in os.walk(pasta_musicas, followlinks=False):
        subpastas[:] = sorted(n for n in subpastas if not os.path.islink(os.path.join(raiz, n)))
        for nome in sorted(nomes):
            caminho = os.path.join(raiz, nome)
            achado = _ID_ARQUIVO.search(nome)
            if achado and os.path.isfile(caminho) and not os.path.islink(caminho):
                arquivos.append((caminho, achado.group(1)))
    # Estrutura antiga: _library/ primeiro; na nova, o arquivo físico fica no artista principal.
    arquivos.sort(key=lambda item: (os.path.basename(os.path.dirname(item[0])) != "_library", item[0]))
    for caminho, video_id in arquivos:
        encontrados.setdefault(video_id, os.path.abspath(caminho))
    return encontrados


# --------------------------------------------------------------------------- abrir e criar

def criar_tabelas(conexao: sqlite3.Connection) -> None:
    conexao.executescript(ESQUEMA)


def _tabelas(conexao: sqlite3.Connection, esquema: str = "main") -> set[str]:
    return {linha[0] for linha in conexao.execute(f"SELECT name FROM {esquema}.sqlite_master WHERE type = 'table'")}


def abrir(
    caminho: str = ARQUIVO_PADRAO,
    *,
    artistas_db: str = "",
    antigos: Iterable[str] = (),
    legado: str = "",
    pasta_csvs: str = "",
    converter: bool = True,
    avisar: Callable[[str], None] = print,
) -> sqlite3.Connection:
    """Abre (ou cria) o banco da biblioteca e anexa o banco de artistas.

    Na primeira vez, se houver bancos do formato antigo (downloads.sqlite3 + musicas.sqlite3
    na mesma pasta, ou o pltube_state.sqlite3 em `legado`), eles são convertidos para este,
    sem internet; os antigos vão para sql/backup/. `antigos` = (downloads, musicas) quando
    não estão na pasta do banco. `pasta_csvs` ajuda a achar os CSVs dos bancos antigos."""
    caminho = os.path.abspath(caminho)
    os.makedirs(os.path.dirname(caminho), exist_ok=True)
    if converter and not os.path.exists(caminho):
        fontes = encontrar_bancos_antigos(caminho, antigos, legado)
        if fontes:
            converter_bancos_antigos(caminho, fontes, pasta_csvs=pasta_csvs, avisar=avisar)
    conexao = sqlite3.connect(caminho, timeout=30)
    try:
        conexao.row_factory = sqlite3.Row
        versao = conexao.execute("PRAGMA user_version").fetchone()[0]
        if versao > VERSAO:
            raise RuntimeError(f"{caminho} foi criado por uma versão mais nova do plpython (formato {versao})")
        if versao < VERSAO and _tabelas(conexao) & {"video_cache", "download_jobs", "metadata_resolution"}:
            raise RuntimeError(f"{caminho} é um banco do formato antigo. Use o padrão ({ARQUIVO_PADRAO}): "
                               "os antigos que estão em sql/ são convertidos sozinhos.")
        conexao.execute("PRAGMA foreign_keys = ON")
        criar_tabelas(conexao)
        if versao < VERSAO:
            conexao.execute(f"PRAGMA user_version = {VERSAO}")
            gravar_info(conexao, "versao", str(VERSAO))
            if not ler_info(conexao, "criado_em"):
                gravar_info(conexao, "criado_em", time.strftime("%Y-%m-%d %H:%M:%S"))
        import banco_artistas

        banco_artistas.anexar(conexao, artistas_db or os.path.join(os.path.dirname(caminho), "artistas.sqlite3"))
        m3u.PASTA_BACKUP = os.path.join(os.path.dirname(caminho), "m3u_backup")
        aplicar_confirmacoes_do_sql(conexao, avisar)
        conexao.commit()
    except BaseException:
        conexao.close()
        raise
    return conexao


def ler_info(conexao: sqlite3.Connection, chave: str, padrao: str = "") -> str:
    linha = conexao.execute("SELECT valor FROM info WHERE chave = ?", (chave,)).fetchone()
    return str(linha[0]) if linha else padrao


def gravar_info(conexao: sqlite3.Connection, chave: str, valor: str) -> None:
    conexao.execute("INSERT INTO info (chave, valor) VALUES (?, ?) "
                    "ON CONFLICT(chave) DO UPDATE SET valor = excluded.valor", (chave, valor))


def pasta_guardada(conexao: sqlite3.Connection, nome: str) -> str:
    """Pasta da biblioteca guardada no banco ("musicas" ou "playlists"); '' se não há."""
    return absoluto(conexao, ler_info(conexao, f"pasta_{nome}"))


def guardar_pasta(conexao: sqlite3.Connection, nome: str, caminho: str) -> None:
    gravar_info(conexao, f"pasta_{nome}", relativo(conexao, caminho))
    conexao.commit()


def escolher_pasta(conexao: sqlite3.Connection, nome: str, explicita: str | None, padrao: str,
                   avisar: Callable[[str], None] = print) -> str:
    """A pasta que vale nesta execução: a da opção (-s/-p), senão a guardada no banco,
    senão o padrão. A primeira usada fica guardada; `plpython.py db move` muda a guardada."""
    guardada = pasta_guardada(conexao, nome)
    if explicita:
        escolhida = os.path.abspath(explicita)
        if not guardada:
            guardar_pasta(conexao, nome, escolhida)
        elif m3u.chave(guardada) != m3u.chave(escolhida):
            rotulo = "músicas" if nome == "musicas" else "M3Us"
            avisar(f"Usando {escolhida} só nesta execução; a pasta de {rotulo} guardada no banco é {guardada} "
                   "(para trocar de vez: plpython.py db move).")
        return escolhida
    if guardada:
        return guardada
    escolhida = os.path.abspath(padrao)
    guardar_pasta(conexao, nome, escolhida)
    return escolhida


# --------------------------------------------------------------------------- músicas

def compactar(resultado: dict[str, Any]) -> dict[str, Any]:
    """A identificação sem a lista de ~40 miniaturas do vídeo (o programa só usa a maior,
    que continua em thumbnail_url e no 1º item da lista)."""
    resultado = copy.deepcopy(resultado)
    if resultado.get("status") in STATUS_ANTIGOS:  # coluna e JSON sempre com o mesmo status
        resultado["status"] = STATUS_ANTIGOS[resultado["status"]]
    metadata = resultado.get("metadata")
    if isinstance(metadata, dict):
        metadata.pop("thumbnails", None)
    origem = resultado.get("source_youtube")
    if isinstance(origem, dict) and isinstance(origem.get("thumbnails"), list):
        origem["thumbnails"] = origem["thumbnails"][:1]
    return resultado


def _lista_artistas(valor: Any) -> list[str]:
    if isinstance(valor, str):
        valor = [valor]
    return [str(item).strip() for item in valor or [] if str(item).strip()]


def colunas_do_resultado(resultado: dict[str, Any]) -> dict[str, Any]:
    """As colunas de music_tracks que espelham a identificação (para consultar e editar no SQL)."""
    metadata = resultado.get("metadata") if isinstance(resultado.get("metadata"), dict) else {}
    status = str(resultado.get("status") or metadata.get("hybrid_status") or NAO_CONFIRMADO)
    status = STATUS_ANTIGOS.get(status, status)
    nota = ""
    if status != CONFIRMADO:
        nota = " | ".join(str(m) for m in (resultado.get("pending_reasons") or []) + (resultado.get("observations") or []))
    try:
        duracao = float(metadata.get("duration") or 0)
    except (TypeError, ValueError):
        duracao = 0.0
    return {
        "video_id": str(metadata.get("id") or resultado.get("video_id") or ""),
        "title": str(metadata.get("title") or ""),
        "artists_json": json.dumps(_lista_artistas(metadata.get("artists")), ensure_ascii=False),
        "album": str(metadata.get("album") or ""),
        "isrc": str(metadata.get("isrc") or ""),
        "duration": duracao,
        "metadata_status": status,
        "review_note": nota,
    }


def _json(texto: str, padrao: Any) -> Any:
    try:
        return json.loads(texto) if texto else padrao
    except (TypeError, ValueError):
        return padrao


def ler_faixa(conexao: sqlite3.Connection, video_key: str) -> dict[str, Any] | None:
    """Tudo de uma música (caminho absoluto, artistas em lista, identificação em dict)."""
    linha = conexao.execute("SELECT * FROM music_tracks WHERE video_key = ?", (video_key,)).fetchone()
    if not linha:
        _v(1, "SQL", f"{video_key}: ainda não está no banco")
        return None
    faixa = dict(linha)
    faixa["audio_path"] = absoluto(conexao, faixa["audio_path"])
    faixa["artists"] = _lista_artistas(_json(faixa.pop("artists_json"), []))
    faixa["result"] = _json(faixa.pop("result_json"), None)
    _v(1, "SQL", f"{video_key}: encontrado no banco (download {faixa['download_status']})")
    return faixa


def registrar_download(
    conexao: sqlite3.Connection,
    video_key: str,
    url: str,
    status: str,
    *,
    video_id: str = "",
    path: str = "",
    error: str = "",
    meta: dict[str, Any] | None = None,
) -> None:
    """Situação do download. `meta` (dados do YouTube) só preenche título/artistas/duração
    enquanto a música ainda não foi identificada."""
    meta = meta or {}
    try:
        duracao = float(meta.get("duration") or 0)
    except (TypeError, ValueError):
        duracao = 0.0
    conexao.execute(
        """INSERT INTO music_tracks
           (video_key, video_id, source_url, download_status, attempts, audio_path, error,
            title, artists_json, duration)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(video_key) DO UPDATE SET
             video_id = CASE WHEN excluded.video_id != '' THEN excluded.video_id ELSE video_id END,
             source_url = CASE WHEN excluded.source_url != '' THEN excluded.source_url ELSE source_url END,
             download_status = excluded.download_status,
             attempts = attempts + (excluded.download_status = 'BAIXANDO'),
             audio_path = CASE WHEN excluded.audio_path != '' THEN excluded.audio_path ELSE audio_path END,
             error = excluded.error,
             title = CASE WHEN result_json = '' AND excluded.title != '' THEN excluded.title ELSE title END,
             artists_json = CASE WHEN result_json = '' AND excluded.title != ''
                                 THEN excluded.artists_json ELSE artists_json END,
             duration = CASE WHEN result_json = '' AND excluded.duration > 0 THEN excluded.duration ELSE duration END,
             updated_at = CURRENT_TIMESTAMP""",
        (
            video_key, str(video_id or meta.get("id") or ""), url or "", status, int(status == BAIXANDO),
            relativo(conexao, path), error or "", str(meta.get("title") or ""),
            json.dumps(_lista_artistas(meta.get("artists")), ensure_ascii=False), duracao,
        ),
    )


def salvar_resolucao(conexao: sqlite3.Connection, video_key: str, resultado: dict[str, Any],
                     audio_path: str = "", *, commit: bool = True) -> None:
    """Grava a identificação (uma cópia só) e as colunas que a espelham."""
    resultado = compactar(resultado)
    colunas = colunas_do_resultado(resultado)
    if _ULTIMO_STATUS.get(video_key) != colunas["metadata_status"]:
        _ULTIMO_STATUS[video_key] = colunas["metadata_status"]
        _v(2, "SQL", f"{video_key}: identificação gravada no banco (status {colunas['metadata_status']})")
    conexao.execute(
        """INSERT INTO music_tracks
           (video_key, video_id, title, artists_json, album, isrc, duration, metadata_status,
            review_note, result_json, audio_path)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(video_key) DO UPDATE SET
             video_id = CASE WHEN excluded.video_id != '' THEN excluded.video_id ELSE video_id END,
             title = excluded.title, artists_json = excluded.artists_json, album = excluded.album,
             isrc = excluded.isrc, duration = excluded.duration, metadata_status = excluded.metadata_status,
             review_note = excluded.review_note, result_json = excluded.result_json,
             audio_path = CASE WHEN excluded.audio_path != '' THEN excluded.audio_path ELSE audio_path END,
             updated_at = CURRENT_TIMESTAMP""",
        (
            video_key, colunas["video_id"], colunas["title"], colunas["artists_json"], colunas["album"],
            colunas["isrc"], colunas["duration"], colunas["metadata_status"], colunas["review_note"],
            json.dumps(resultado, ensure_ascii=False), relativo(conexao, audio_path),
        ),
    )
    if commit:
        conexao.commit()


def carregar_resolucao(conexao: sqlite3.Connection, video_key: str) -> dict[str, Any] | None:
    """{"result": identificação, "audio_path": MP3 absoluto} ou None se ainda não identificada."""
    linha = conexao.execute(
        "SELECT result_json, audio_path FROM music_tracks WHERE video_key = ? AND result_json != ''",
        (video_key,),
    ).fetchone()
    resultado = _json(linha["result_json"], None) if linha else None
    if not isinstance(resultado, dict):
        _v(2, "SQL", f"{video_key}: sem identificação salva")
        return None
    _v(1, "SQL", f"{video_key}: identificação salva encontrada (status {resultado.get('status')})")
    return {"result": resultado, "audio_path": absoluto(conexao, linha["audio_path"])}


def mudar_caminho(conexao: sqlite3.Connection, video_key: str, novo: str) -> None:
    conexao.execute("UPDATE music_tracks SET audio_path = ?, updated_at = CURRENT_TIMESTAMP WHERE video_key = ?",
                    (relativo(conexao, novo), video_key))


def aplicar_confirmacoes_do_sql(conexao: sqlite3.Connection, avisar: Callable[[str], None] = print) -> int:
    """Você confere no SQL: em music_tracks, troque metadata_status para CONFIRMADO (e, se
    precisar, corrija title e artists_json). Na próxima execução isso vale para a identificação
    salva, os artistas entram no banco de artistas e o `update` move o MP3 e regrava as tags."""
    import banco_artistas

    linhas = conexao.execute(
        """SELECT video_key, title, artists_json, result_json FROM music_tracks
           WHERE metadata_status = 'CONFIRMADO' AND result_json != '' AND json_valid(result_json)
             AND COALESCE(json_extract(result_json, '$.status'), '') != 'CONFIRMADO'"""
    ).fetchall()
    for linha in linhas:
        resultado = _json(linha["result_json"], None)
        artistas = _lista_artistas(_json(linha["artists_json"], []))
        if not isinstance(resultado, dict):
            continue
        metadata = resultado.setdefault("metadata", {})
        if linha["title"]:
            metadata["title"] = linha["title"]
        if artistas:
            metadata["artists"], metadata["artist"] = artistas, artistas[0]
        resultado["status"] = CONFIRMADO
        resultado["observations"] = []
        resultado["pending_reasons"] = []
        resultado.setdefault("provenance", {})["artists"] = "manual"
        resultado["confidence"] = {"title": "confirmada_manual", "artists": "confirmada_manual"}
        resultado["manual_review"] = {"fields": ["title", "artists"], "confirmed": True, "via": "sql"}
        salvar_resolucao(conexao, linha["video_key"], resultado)
        for nome in artistas:
            banco_artistas.adicionar(conexao, nome, "manual")
    if linhas:
        avisar(f"{len(linhas)} faixa(s) confirmada(s) por você no SQL; rode o update para mover/regravar os MP3.")
    return len(linhas)


# --------------------------------------------------------------------------- playlists

def _playlist(conexao: sqlite3.Connection, linha: sqlite3.Row, m3u: str) -> dict[str, Any]:
    return {"id": int(linha["id"]), "name": linha["name"], "csv": absoluto(conexao, linha["csv_path"]),
            "m3u": m3u, "signature": linha["csv_signature"], "next_row": int(linha["next_row"]),
            "complete": bool(linha["complete"]), "total_rows": int(linha["total_rows"])}


def playlist_do_csv(conexao: sqlite3.Connection, csv_path: str, assinatura: str, m3u_padrao: str,
                    m3u_explicita: bool = False, avisar: Callable[[str], None] = print) -> dict[str, Any]:
    """A playlist de um CSV, pelo caminho. Se o CSV foi renomeado ou movido (mesma assinatura
    e o arquivo antigo sumiu), a playlist continua a mesma: o banco passa a guardar o caminho
    novo e a M3U acompanha o nome novo. A M3U fica onde já estava, salvo com -p."""
    csv_path = os.path.abspath(csv_path)
    nome = os.path.splitext(os.path.basename(csv_path))[0]
    rel = relativo(conexao, csv_path)
    linha = conexao.execute("SELECT * FROM playlists WHERE source = 'csv' AND csv_path = ?", (rel,)).fetchone()
    if linha is None:
        antiga = None
        for candidata in conexao.execute(
                "SELECT * FROM playlists WHERE source = 'csv' AND csv_path != '' AND csv_signature = ?", (assinatura,)):
            if assinatura and not os.path.isfile(absoluto(conexao, candidata["csv_path"])):
                antiga = candidata
                break
        if antiga is None:  # veio do banco antigo sem o CSV achado: o mesmo nome
            sem_csv = conexao.execute(
                "SELECT * FROM playlists WHERE source = 'csv' AND csv_path = '' AND name = ?", (nome,)).fetchall()
            antiga = sem_csv[0] if len(sem_csv) == 1 else None
        if antiga is not None:
            conexao.execute("UPDATE playlists SET csv_path = ?, name = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                            (rel, nome, antiga["id"]))
            if antiga["csv_path"]:
                avisar(f"Playlist '{antiga['name']}': o CSV mudou de lugar/nome → {os.path.relpath(csv_path)}")
            m3u_antiga = absoluto(conexao, antiga["m3u_path"])
            if antiga["name"] != nome and m3u_antiga and \
                    os.path.splitext(os.path.basename(m3u_antiga))[0] == antiga["name"]:
                # A M3U acompanha o nome novo do CSV (songs1.csv → songs.csv: songs1.m3u → songs.m3u).
                nova = os.path.join(os.path.dirname(m3u_antiga), nome + ".m3u")
                if os.path.exists(nova) and os.path.isfile(m3u_antiga):
                    avisar(f"A M3U continua com o nome antigo ({os.path.basename(m3u_antiga)}): "
                           f"já existe outra chamada {os.path.basename(nova)}.")
                else:
                    if os.path.isfile(m3u_antiga):
                        os.rename(m3u_antiga, nova)
                        avisar(f"M3U renomeada junto: {os.path.basename(m3u_antiga)} → {os.path.basename(nova)}")
                    conexao.execute("UPDATE playlists SET m3u_path = ? WHERE id = ?",
                                    (relativo(conexao, nova), antiga["id"]))
        else:
            conexao.execute("INSERT INTO playlists (name, source, csv_path, m3u_path) VALUES (?, 'csv', ?, ?)",
                            (nome, rel, relativo(conexao, m3u_padrao)))
        conexao.commit()
        linha = conexao.execute("SELECT * FROM playlists WHERE source = 'csv' AND csv_path = ?", (rel,)).fetchone()
    guardada = absoluto(conexao, linha["m3u_path"])
    m3u_final = guardada
    if not guardada or (m3u_explicita and m3u.chave(guardada) != m3u.chave(m3u_padrao)):
        m3u_final = os.path.abspath(m3u_padrao)
        if guardada and os.path.isfile(guardada):
            avisar(f"M3U de '{linha['name']}' agora em {m3u_final} (a anterior ficou em {guardada}).")
        conexao.execute("UPDATE playlists SET m3u_path = ? WHERE id = ?", (relativo(conexao, m3u_final), linha["id"]))
        conexao.commit()
    return _playlist(conexao, linha, m3u_final)


def limpar_itens(conexao: sqlite3.Connection, playlist_id: int) -> None:
    conexao.execute("DELETE FROM playlist_items WHERE playlist_id = ?", (playlist_id,))


def salvar_progresso(conexao: sqlite3.Connection, playlist_id: int, assinatura: str, proxima: int,
                     completo: bool = False, total: int = 0) -> None:
    conexao.execute(
        "UPDATE playlists SET csv_signature = ?, next_row = ?, complete = ?, total_rows = ?, "
        "updated_at = CURRENT_TIMESTAMP WHERE id = ?", (assinatura, proxima, int(completo), total, playlist_id))
    conexao.commit()


def salvar_item(conexao: sqlite3.Connection, playlist_id: int, posicao: int, video_key: str) -> None:
    conexao.execute("INSERT OR REPLACE INTO playlist_items (playlist_id, position, video_key) VALUES (?, ?, ?)",
                    (playlist_id, posicao, video_key))


def itens_da_playlist(conexao: sqlite3.Connection, playlist_id: int) -> list[tuple[str, str, float, str]]:
    """(título, artistas, duração, MP3) na ordem do CSV, para escrever a M3U."""
    linhas = conexao.execute(
        """SELECT t.title, t.artists_json, t.duration, t.audio_path FROM playlist_items i
           JOIN music_tracks t ON t.video_key = i.video_key
           WHERE i.playlist_id = ? ORDER BY i.position""", (playlist_id,)).fetchall()
    return [(linha["title"], ", ".join(_lista_artistas(_json(linha["artists_json"], []))), float(linha["duration"] or 0),
             absoluto(conexao, linha["audio_path"])) for linha in linhas]


def falta_identificar(conexao: sqlite3.Connection, playlist_id: int) -> bool:
    return bool(conexao.execute(
        """SELECT 1 FROM playlist_items i LEFT JOIN music_tracks t ON t.video_key = i.video_key
           WHERE i.playlist_id = ? AND (t.video_key IS NULL OR t.result_json = '') LIMIT 1""",
        (playlist_id,)).fetchone())


def registrar_m3u(conexao: sqlite3.Connection, nome: str, arquivo: str, origem: str, origem_id: str) -> None:
    """Guarda onde fica a M3U de uma playlist que não vem de CSV (Spotify)."""
    linha = conexao.execute("SELECT id FROM playlists WHERE source = ? AND source_id = ?", (origem, origem_id)).fetchone()
    if linha:
        conexao.execute("UPDATE playlists SET name = ?, m3u_path = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                        (nome, relativo(conexao, arquivo), linha[0]))
    else:
        conexao.execute("INSERT INTO playlists (name, source, source_id, m3u_path) VALUES (?, ?, ?, ?)",
                        (nome, origem, origem_id, relativo(conexao, arquivo)))


def pastas_m3u(conexao: sqlite3.Connection, extras: Iterable[str] = ()) -> list[str]:
    """Todas as pastas com M3U da biblioteca: as de cada playlist e as pedidas."""
    pastas = [os.path.abspath(p) for p in extras if p]
    pastas += [os.path.dirname(absoluto(conexao, linha[0]))
               for linha in conexao.execute("SELECT DISTINCT m3u_path FROM playlists WHERE m3u_path != ''")]
    return list({m3u.chave(p): p for p in pastas}.values())


def extinf_da_faixa(conexao: sqlite3.Connection, video_key: str) -> str | None:
    linha = conexao.execute("SELECT title, artists_json, duration FROM music_tracks WHERE video_key = ?",
                            (video_key,)).fetchone()
    if not linha:
        return None
    return m3u.extinf(linha["duration"], ", ".join(_lista_artistas(_json(linha["artists_json"], []))), linha["title"])


# --------------------------------------------------------------------------- reparo de caminhos

def reparar_caminhos(conexao: sqlite3.Connection, pasta_musicas: str, pastas: Iterable[str] = (), *,
                     indice: dict[str, str] | None = None, aplicar: bool = True) -> dict[str, Any]:
    """MP3 que mudaram de lugar por fora do programa (pasta renomeada, songs1 → songs,
    arquivo movido à mão): acha cada um pelo [ID do vídeo] no nome e acerta o caminho no
    banco e nas M3Us. Não move nem apaga nenhum arquivo."""
    faltando = []
    for linha in conexao.execute("SELECT video_key, video_id, audio_path FROM music_tracks WHERE audio_path != ''"):
        caminho = absoluto(conexao, linha["audio_path"])
        if not os.path.isfile(caminho):
            faltando.append((linha["video_key"], linha["video_id"], caminho))
    relatorio: dict[str, Any] = {"banco": 0, "sem_arquivo": 0, "m3u": {}}
    if not faltando:
        return relatorio
    if indice is None:
        indice = indice_de_arquivos(pasta_musicas)
    trocas: dict[str, tuple[str, str | None]] = {}
    for video_key, video_id, antigo in faltando:
        novo = indice.get(video_id or video_key.partition(":")[2])
        if not novo or not os.path.isfile(novo):
            relatorio["sem_arquivo"] += 1
            continue
        trocas[m3u.chave(antigo)] = (novo, None)
        if aplicar:
            mudar_caminho(conexao, video_key, novo)
    relatorio["banco"] = len(trocas)
    if aplicar:
        conexao.commit()
    relatorio["m3u"] = m3u.trocar(m3u.arquivos(pastas), trocas, aplicar=aplicar)
    return relatorio


def biblioteca_sumiu(conexao: sqlite3.Connection, pasta_musicas: str, no_download: bool = True) -> str:
    """Aviso (ou '') quando nenhum MP3 baixado é achado: pasta renomeada ou movida por fora,
    ou disco externo desconectado. Nesse caso o download não deve baixar tudo de novo."""
    caminhos = [absoluto(conexao, linha[0]) for linha in conexao.execute(
        "SELECT audio_path FROM music_tracks WHERE download_status = 'CONCLUIDO' AND audio_path != ''")]
    if len(caminhos) < 3 or any(os.path.isfile(c) for c in caminhos):
        return ""
    antiga = os.path.relpath(pasta_musicas) if os.path.isabs(pasta_musicas) else pasta_musicas
    situacao = "não existe" if not os.path.isdir(pasta_musicas) else "não tem nenhum deles"
    texto = (f"o banco tem {len(caminhos)} música(s) baixada(s), mas a pasta de músicas ({antiga}) {situacao}.\n"
             f"  • Renomeou ou moveu a pasta? Rode: plpython.py db move {antiga} NOVA_PASTA -y\n"
             "    (acerta o banco e as M3Us; depois os comandos usam a pasta nova sozinhos)\n"
             "  • É um disco externo? Conecte e rode de novo.")
    if no_download:
        return "Parado sem baixar nada: " + texto + "\n  • Quer mesmo baixar tudo de novo? Indique a pasta com -s PASTA."
    return texto[0].upper() + texto[1:]


def texto_do_reparo(relatorio: dict[str, Any]) -> str:
    """Uma linha para o usuário sobre o que `reparar_caminhos` achou/acertou."""
    partes = [f"{relatorio['banco']} MP3 mudaram de lugar por fora do programa; o banco já aponta para o lugar novo"]
    linhas = sum(relatorio.get("m3u", {}).values())
    if linhas:
        partes.append(f"{linhas} linha(s) em {len(relatorio['m3u'])} M3U acertada(s)")
        if m3u.pasta_das_copias():
            partes.append(f"cópia das M3Us anteriores em {os.path.relpath(m3u.pasta_das_copias())}")
    if relatorio.get("sem_arquivo"):
        partes.append(f"{relatorio['sem_arquivo']} continuam sem o MP3 (são baixadas de novo no download)")
    return "; ".join(partes) + "."


def atualizar_caminhos(conexao: sqlite3.Connection, origem: str, destino: str, aplicar: bool = True) -> dict[str, int]:
    """Tudo o que o banco guarda dentro de `origem` passa a apontar para `destino`
    (MP3, CSVs, M3Us e as pastas da biblioteca). Usado pelo `db move`."""
    contagem = {"musicas": 0, "csvs": 0, "m3us": 0, "pastas": 0}
    for linha in conexao.execute("SELECT video_key, audio_path FROM music_tracks WHERE audio_path != ''").fetchall():
        novo = traduzir(absoluto(conexao, linha["audio_path"]), origem, destino)
        if novo:
            contagem["musicas"] += 1
            if aplicar:
                mudar_caminho(conexao, linha["video_key"], novo)
    for linha in conexao.execute("SELECT id, csv_path, m3u_path FROM playlists").fetchall():
        for coluna, rotulo in (("csv_path", "csvs"), ("m3u_path", "m3us")):
            novo = traduzir(absoluto(conexao, linha[coluna]), origem, destino) if linha[coluna] else None
            if novo:
                contagem[rotulo] += 1
                if aplicar:
                    conexao.execute(f"UPDATE playlists SET {coluna} = ? WHERE id = ?", (relativo(conexao, novo), linha["id"]))
    for nome in PASTAS:
        novo = traduzir(pasta_guardada(conexao, nome), origem, destino)
        if novo:
            contagem["pastas"] += 1
            if aplicar:
                gravar_info(conexao, f"pasta_{nome}", relativo(conexao, novo))
    if aplicar:
        conexao.commit()
    return contagem


# --------------------------------------------------------------------------- dados dentro do MP3

def dados_para_mp3(resultado: dict[str, Any]) -> str:
    """O texto da tag PLTUBE_DADOS: a identificação compacta, em JSON."""
    return json.dumps({"formato": 1, "resultado": compactar(resultado)}, ensure_ascii=False, separators=(",", ":"))


def ler_tags_pltube(caminho: str) -> tuple[dict[str, Any] | None, str]:
    """(identificação guardada no MP3 ou None, status da tag PLTUBE_METADATA_STATUS)."""
    try:
        from mutagen.id3 import ID3
    except ImportError:
        return None, ""
    try:
        tags = ID3(caminho)
    except Exception:  # noqa: BLE001 - sem tag ou arquivo estranho
        return None, ""
    status = str(tags.get("TXXX:PLTUBE_METADATA_STATUS") or "").strip()
    bruto = str(tags.get(f"TXXX:{TAG_DADOS}") or "")
    dados = _json(bruto, None)
    resultado = dados.get("resultado") if isinstance(dados, dict) else None
    if not isinstance(resultado, dict) or not isinstance(resultado.get("metadata"), dict):
        return None, status
    return resultado, status


def gravar_dados_no_mp3(caminho: str, resultado: dict[str, Any], aplicar: bool = True) -> bool:
    """Grava só a tag PLTUBE_DADOS (as outras tags ficam como estão). True se mudou
    (ou, sem `aplicar`, se mudaria)."""
    from mutagen.id3 import ID3, ID3NoHeaderError, TXXX

    try:
        tags = ID3(caminho)
    except ID3NoHeaderError:
        tags = ID3()
    novo = dados_para_mp3(resultado)
    if str(tags.get(f"TXXX:{TAG_DADOS}") or "") == novo:
        return False
    if not aplicar:
        return True
    tags.delall(f"TXXX:{TAG_DADOS}")
    tags.add(TXXX(encoding=3, desc=TAG_DADOS, text=[novo]))
    tags.save(caminho)
    return True


# --------------------------------------------------------------------------- bancos antigos

def encontrar_bancos_antigos(caminho_novo: str, antigos: Iterable[str] = (), legado: str = "") -> list[dict[str, str]]:
    """Bancos do formato antigo que ainda não foram convertidos."""
    pasta_nova = os.path.dirname(os.path.abspath(caminho_novo))
    antigos = list(antigos or [])
    downloads = os.path.abspath(antigos[0]) if len(antigos) > 0 and antigos[0] else \
        os.path.join(pasta_nova, "downloads.sqlite3")
    musicas = os.path.abspath(antigos[1]) if len(antigos) > 1 and antigos[1] else \
        os.path.join(pasta_nova, "musicas.sqlite3")
    if os.path.isfile(downloads) or os.path.isfile(musicas):
        # O pltube_state.sqlite3 já foi copiado para estes dois no primeiro download da versão 2.
        return [{"downloads": downloads if os.path.isfile(downloads) else "",
                 "musicas": musicas if os.path.isfile(musicas) else ""}]
    if legado and os.path.isfile(legado):
        return [{"downloads": os.path.abspath(legado), "musicas": os.path.abspath(legado), "legado": "1"}]
    return []


def _abrir_leitura(caminho: str, temporarios: list[str]) -> sqlite3.Connection:
    """Abre um banco antigo só para leitura (nada é escrito nele)."""
    uri = "file:" + urllib.request.pathname2url(os.path.abspath(caminho)) + "?mode=ro"
    conexao = sqlite3.connect(uri, uri=True, timeout=30)
    try:
        conexao.execute("SELECT name FROM sqlite_master LIMIT 1").fetchall()
    except sqlite3.DatabaseError as exc:
        conexao.close()
        if not isinstance(exc, sqlite3.OperationalError):
            raise  # arquivo corrompido: a conversão para sem mexer em nada
        # Diário pendente de uma queda: abre uma cópia (o original fica intacto).
        pasta = tempfile.mkdtemp(prefix="plpython-conversao-")
        temporarios.append(pasta)
        copia = os.path.join(pasta, os.path.basename(caminho))
        for sufixo in ("", "-journal", "-wal", "-shm"):
            if os.path.exists(caminho + sufixo):
                shutil.copy2(caminho + sufixo, copia + sufixo)
        conexao = sqlite3.connect(copia, timeout=30)
    conexao.row_factory = sqlite3.Row
    return conexao


def _ler_tabela(conexao: sqlite3.Connection, tabela: str) -> list[dict[str, Any]]:
    if tabela not in _tabelas(conexao):
        return []
    return [dict(linha) for linha in conexao.execute(f"SELECT * FROM {tabela}")]


def _resolver(base: str, caminho: str) -> str:
    if not caminho:
        return ""
    return os.path.normpath(caminho if os.path.isabs(caminho) else os.path.join(base, caminho))


def _achar_csv(chave_antiga: str, assinatura: str, pasta_csvs: str, trabalho: str) -> str:
    """O CSV de uma chave antiga (que guardava só o nome, relativo ao -c daquela vez)."""
    if os.path.isabs(chave_antiga):
        return chave_antiga if os.path.isfile(chave_antiga) else ""
    candidatos: dict[str, str] = {}
    for base in (pasta_csvs, os.path.join(trabalho, "csvs"), trabalho):
        if base:
            c = os.path.normpath(os.path.join(base, chave_antiga))
            if os.path.isfile(c):
                candidatos.setdefault(m3u.chave(c), c)
    raiz = os.path.join(trabalho, "csvs")
    nome = os.path.basename(chave_antiga)
    if os.path.isdir(raiz):
        for pasta_atual, subpastas, arquivos in os.walk(raiz):
            if pasta_atual[len(raiz):].count(os.sep) >= 3:
                subpastas[:] = []
            if nome in arquivos:
                c = os.path.join(pasta_atual, nome)
                candidatos.setdefault(m3u.chave(c), c)
    lista = list(candidatos.values())
    if assinatura:
        exatos = [c for c in lista if assinatura_csv(c) == assinatura]
        if len(exatos) == 1:
            return exatos[0]
    if len(lista) == 1:
        return lista[0]
    if pasta_csvs and os.path.isfile(os.path.join(pasta_csvs, chave_antiga)):
        return os.path.normpath(os.path.join(pasta_csvs, chave_antiga))
    return ""  # não achado ou ambíguo: o download liga pelo nome depois


def _achar_m3u(nome: str, trabalho: str) -> str:
    candidatos = [os.path.join(trabalho, "playlists"), os.path.join(trabalho, "csvs", "playlists")]
    try:
        candidatos += sorted(os.path.join(trabalho, p) for p in os.listdir(trabalho)
                             if os.path.isdir(os.path.join(trabalho, p)) and not p.startswith("."))
    except OSError:
        pass
    for pasta_m3u in candidatos:
        arquivo = os.path.join(pasta_m3u, nome + ".m3u")
        if os.path.isfile(arquivo):
            return arquivo
    return ""


def _mais_comum(caminhos: Iterable[str]) -> str:
    contagem = Counter(m3u.chave(c) for c in caminhos if c)
    if not contagem:
        return ""
    escolhida = contagem.most_common(1)[0][0]
    return next(c for c in caminhos if c and m3u.chave(c) == escolhida)


def converter_bancos_antigos(destino: str, fontes: list[dict[str, str]], *, pasta_csvs: str = "",
                             avisar: Callable[[str], None] = print) -> dict[str, int]:
    """Converte os bancos antigos para o banco único, sem internet e sem tocar nos MP3.

    O banco novo é montado num arquivo temporário e conferido; só no fim ele vira o
    oficial e os antigos vão para sql/backup/<data-hora>/. Se algo falhar, nada muda."""
    destino = os.path.abspath(destino)
    pasta_nova = os.path.dirname(destino)
    trabalho = os.path.dirname(pasta_nova)
    temporario = destino + ".convertendo"
    for sufixo in ("", "-journal"):
        if os.path.exists(temporario + sufixo):
            os.unlink(temporario + sufixo)
    avisar("Convertendo o banco para o formato novo (um arquivo, sem dados repetidos). "
           "Não usa a internet nem baixa nada…")
    temporarios: list[str] = []
    faixas: dict[str, dict[str, Any]] = {}
    chaves_csv: dict[str, dict[str, Any]] = {}
    correcoes: list[dict[str, Any]] = []
    ilegiveis = 0
    origem_texto = []

    def faixa(chave: str) -> dict[str, Any]:
        return faixas.setdefault(chave, {"video_key": chave, "caminhos": [], "fontes": {}})

    try:
        for numero, fonte in enumerate(fontes):
            prioridade = numero
            base = os.path.dirname(fonte.get("downloads") or fonte.get("musicas"))
            origem_texto.append(" + ".join(dict.fromkeys(
                os.path.basename(c) for c in (fonte.get("downloads", ""), fonte.get("musicas", "")) if c)))
            con_d = con_m = None
            try:
                con_d = _abrir_leitura(fonte["downloads"], temporarios) if fonte.get("downloads") else None
                con_m = (con_d if fonte.get("musicas") == fonte.get("downloads")
                         else _abrir_leitura(fonte["musicas"], temporarios) if fonte.get("musicas") else None)
                tabelas = {}
                for nome_tabela in ("download_jobs", "video_cache", "csv_progress", "playlist_items"):
                    tabelas[nome_tabela] = _ler_tabela(con_d, nome_tabela) if con_d is not None else []
                for nome_tabela in ("metadata_resolution", "music_tracks", "correcoes_artistas"):
                    tabelas[nome_tabela] = _ler_tabela(con_m, nome_tabela) if con_m is not None else []
            finally:
                for con in {id(c): c for c in (con_d, con_m) if c is not None}.values():
                    con.close()

            for nome_tabela in ("download_jobs", "video_cache", "metadata_resolution", "music_tracks"):
                for linha in tabelas[nome_tabela]:
                    f = faixa(linha["video_key"])
                    if nome_tabela in f["fontes"] and f["fontes"][nome_tabela][0] <= prioridade:
                        continue
                    f["fontes"][nome_tabela] = (prioridade, linha, base)
            for linha in tabelas["playlist_items"]:
                f = faixa(linha["video_key"])
                f["caminhos"].append(_resolver(base, linha.get("path") or ""))
                f.setdefault("item", linha)
                k = linha["csv_path"]
                chaves_csv.setdefault(k, {"itens": {}, "progresso": None})
                chaves_csv[k]["itens"].setdefault(int(linha["row_index"]), linha["video_key"])
            for linha in tabelas["csv_progress"]:
                chaves_csv.setdefault(linha["csv_path"], {"itens": {}, "progresso": None})
                if chaves_csv[linha["csv_path"]]["progresso"] is None:
                    chaves_csv[linha["csv_path"]]["progresso"] = linha
            vistos = {(c["chave"], c["video_key"]) for c in correcoes}
            correcoes += [c for c in tabelas["correcoes_artistas"] if (c["chave"], c["video_key"]) not in vistos]

        # ------------------------------------------------ banco novo (temporário)
        novo = sqlite3.connect(temporario)
        novo.row_factory = sqlite3.Row
        try:
            criar_tabelas(novo)
            agora = time.strftime("%Y-%m-%d %H:%M:%S")
            for chave, f in faixas.items():
                jobs = f["fontes"].get("download_jobs", (0, {}, ""))
                cache = f["fontes"].get("video_cache", (0, {}, ""))
                res = f["fontes"].get("metadata_resolution", (0, {}, ""))
                trilha = f["fontes"].get("music_tracks", (0, {}, ""))
                jobs_l, cache_l, res_l, trilha_l = jobs[1], cache[1], res[1], trilha[1]
                video_id = next((str(v) for v in (jobs_l.get("video_id"), cache_l.get("video_id"),
                                                  res_l.get("video_id"), trilha_l.get("video_id")) if v), "")
                if not video_id and chave.startswith("youtube:"):
                    video_id = chave.partition(":")[2]
                url = jobs_l.get("source_url") or cache_l.get("source_url") or (
                    f"https://www.youtube.com/watch?v={video_id}" if chave.startswith("youtube:") else "")
                caminhos = [_resolver(res[2], res_l.get("audio_path") or ""), _resolver(cache[2], cache_l.get("path") or ""),
                            _resolver(jobs[2], jobs_l.get("audio_path") or "")] + f["caminhos"]
                caminhos = [c for c in caminhos if c]
                caminho = next((c for c in caminhos if os.path.isfile(c)), caminhos[0] if caminhos else "")

                resultado = None
                if res_l.get("result_json"):
                    resultado = _json(res_l["result_json"], None)
                    if not isinstance(resultado, dict):
                        ilegiveis += 1
                        resultado = None
                if resultado is not None:
                    status = str(resultado.get("status") or res_l.get("status") or NAO_CONFIRMADO)
                    resultado["status"] = STATUS_ANTIGOS.get(status, status)
                    resultado = compactar(resultado)

                status_jobs, status_cache = jobs_l.get("status") or "", cache_l.get("status") or ""
                if caminho and os.path.isfile(caminho) or status_jobs == CONCLUIDO or status_cache == "complete":
                    download = CONCLUIDO
                elif status_jobs == ERRO or status_cache == "failed":
                    download = ERRO
                elif status_jobs in (METADADOS, BAIXANDO) or status_cache == "metadata" or resultado is not None:
                    download = METADADOS
                else:
                    download = PENDENTE

                if resultado is not None:
                    colunas = colunas_do_resultado(resultado)
                    if (trilha_l.get("metadata_status") == CONFIRMADO and resultado.get("status") != CONFIRMADO):
                        # Confirmado por você no SQL e ainda não aplicado: vale na abertura do banco.
                        colunas.update(metadata_status=CONFIRMADO, title=trilha_l.get("title") or colunas["title"],
                                       artists_json=trilha_l.get("artists_json") or colunas["artists_json"])
                else:
                    item = f.get("item") or {}
                    artistas = _json(cache_l.get("artists_json") or trilha_l.get("artists_json") or "", None)
                    if not isinstance(artistas, list):
                        artistas = [a.strip() for a in str(item.get("artist") or "").split(",") if a.strip()]
                    colunas = {
                        "video_id": video_id, "title": cache_l.get("title") or trilha_l.get("title") or item.get("title") or "",
                        "artists_json": json.dumps(_lista_artistas(artistas), ensure_ascii=False),
                        "album": trilha_l.get("album") or "", "isrc": trilha_l.get("isrc") or "",
                        "duration": float(cache_l.get("duration") or trilha_l.get("duration") or item.get("duration") or 0),
                        "metadata_status": "", "review_note": "",
                    }
                datas = [d for d in (jobs_l.get("updated_at"), res_l.get("updated_at"), trilha_l.get("updated_at")) if d]
                novo.execute(
                    """INSERT INTO music_tracks (video_key, video_id, source_url, download_status, attempts, error,
                       audio_path, title, artists_json, album, isrc, duration, metadata_status, review_note,
                       result_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (chave, video_id or colunas["video_id"], url, download, int(jobs_l.get("attempts") or 0),
                     str(jobs_l.get("error") or cache_l.get("error") or ""), relativo(novo, caminho),
                     colunas["title"], colunas["artists_json"], colunas["album"], colunas["isrc"], colunas["duration"],
                     colunas["metadata_status"], colunas["review_note"],
                     json.dumps(resultado, ensure_ascii=False) if resultado is not None else "",
                     jobs_l.get("created_at") or agora, max(datas) if datas else agora),
                )

            # Playlists: a chave antiga era só o nome do CSV; procura o arquivo de verdade.
            def qualidade(item: tuple[str, dict[str, Any]]) -> tuple:
                progresso = item[1]["progresso"] or {}
                return (-int(progresso.get("complete") or 0), -int(progresso.get("next_row") or 0), item[0])

            csvs_achados, m3us_achadas = [], []
            por_csv: dict[str, int] = {}
            for chave_antiga, dados in sorted(chaves_csv.items(), key=qualidade):
                progresso = dados["progresso"] or {}
                nome = os.path.splitext(os.path.basename(chave_antiga))[0]
                csv_abs = _achar_csv(chave_antiga, str(progresso.get("signature") or ""), pasta_csvs, trabalho)
                if csv_abs and m3u.chave(csv_abs) in por_csv:
                    continue  # duas chaves antigas para o mesmo CSV: fica a mais adiantada
                m3u_abs = _achar_m3u(nome, trabalho)
                cursor = novo.execute(
                    """INSERT INTO playlists (name, source, csv_path, m3u_path, csv_signature, next_row, complete, total_rows)
                       VALUES (?, 'csv', ?, ?, ?, ?, ?, ?)""",
                    (nome, relativo(novo, csv_abs), relativo(novo, m3u_abs), str(progresso.get("signature") or ""),
                     int(progresso.get("next_row") or 0), int(progresso.get("complete") or 0),
                     int(progresso.get("total_rows") or 0)))
                if csv_abs:
                    por_csv[m3u.chave(csv_abs)] = int(cursor.lastrowid)
                    csvs_achados.append(os.path.dirname(csv_abs))
                if m3u_abs:
                    m3us_achadas.append(os.path.dirname(m3u_abs))
                for posicao, video_key in sorted(dados["itens"].items()):
                    novo.execute("INSERT OR IGNORE INTO playlist_items (playlist_id, position, video_key) VALUES (?, ?, ?)",
                                 (cursor.lastrowid, posicao, video_key))

            for c in correcoes:
                novo.execute("INSERT OR IGNORE INTO correcoes_artistas (chave, de_json, para_json, video_key, canal, criada_em)"
                             " VALUES (?, ?, ?, ?, ?, ?)", (c["chave"], c["de_json"], c["para_json"], c["video_key"],
                                                            c.get("canal") or "", c.get("criada_em") or agora))

            # Pastas da biblioteca: a mais usada pelos MP3 (songs/<artista>/arquivo) e pelas M3Us.
            pastas_musicas = [os.path.dirname(os.path.dirname(absoluto(novo, l[0])))
                              for l in novo.execute("SELECT audio_path FROM music_tracks WHERE audio_path != ''")
                              if os.path.isfile(absoluto(novo, l[0]))]
            for nome, escolhida in (("musicas", _mais_comum(pastas_musicas)), ("playlists", _mais_comum(m3us_achadas))):
                if escolhida:
                    gravar_info(novo, f"pasta_{nome}", relativo(novo, escolhida))
            gravar_info(novo, "versao", str(VERSAO))
            gravar_info(novo, "criado_em", agora)
            gravar_info(novo, "convertido_de", "; ".join(origem_texto))
            novo.execute(f"PRAGMA user_version = {VERSAO}")

            # Conferência: nada pode ter ficado para trás.
            esperado = {
                "musicas": len(faixas),
                "identificadas": sum(1 for f in faixas.values() if f["fontes"].get("metadata_resolution")) - ilegiveis,
                "itens": sum(len(d["itens"]) for k, d in chaves_csv.items()),
                "correcoes": len(correcoes),
            }
            obtido = {
                "musicas": novo.execute("SELECT COUNT(*) FROM music_tracks").fetchone()[0],
                "identificadas": novo.execute("SELECT COUNT(*) FROM music_tracks WHERE result_json != ''").fetchone()[0],
                "itens": novo.execute("SELECT COUNT(*) FROM playlist_items").fetchone()[0],
                "correcoes": novo.execute("SELECT COUNT(*) FROM correcoes_artistas").fetchone()[0],
            }
            descartados = esperado["itens"] - obtido["itens"]  # só de chaves repetidas do mesmo CSV
            if any(obtido[k] != esperado[k] for k in ("musicas", "identificadas", "correcoes")) or descartados < 0:
                raise RuntimeError(f"a conferência da conversão falhou (esperado {esperado}, obtido {obtido})")
            novo.commit()
            novo.execute("VACUUM")
        finally:
            novo.close()

        os.replace(temporario, destino)
        copia = os.path.join(pasta_nova, "backup", "antes-da-versao-3-" + time.strftime("%Y%m%d-%H%M%S"))
        guardados = _guardar_antigos(fontes, copia, avisar)
        antes = sum(os.path.getsize(os.path.join(copia, n)) for n in os.listdir(copia)) if guardados else 0
        depois = os.path.getsize(destino)
        avisar(f"Banco convertido: {obtido['musicas']} música(s), {len(chaves_csv)} playlist(s), "
               f"{obtido['itens']} item(ns) de playlist e {obtido['correcoes']} correção(ões) de artista.")
        if antes:
            avisar(f"Tamanho: {antes / 1048576:.1f} MB → {depois / 1048576:.1f} MB.")
        if guardados:
            avisar(f"Os bancos antigos foram guardados em {os.path.relpath(copia)} (nada foi apagado).")
        if ilegiveis:
            avisar(f"Aviso: {ilegiveis} identificação(ões) ilegível(is) no banco antigo ficaram só no backup; "
                   "o update identifica essas músicas de novo.")
        return obtido
    except BaseException:
        if os.path.exists(temporario):
            os.unlink(temporario)
        raise
    finally:
        for pasta_temp in temporarios:
            shutil.rmtree(pasta_temp, ignore_errors=True)


def _guardar_antigos(fontes: list[dict[str, str]], copia: str, avisar: Callable[[str], None]) -> list[str]:
    """Move os bancos antigos da pasta sql/ para o backup (o pltube_state antigo fica onde está)."""
    guardados = []
    for fonte in fontes:
        if fonte.get("legado"):
            continue
        for arquivo in {fonte.get("downloads", ""), fonte.get("musicas", "")}:
            if not arquivo or not os.path.isfile(arquivo):
                continue
            os.makedirs(copia, exist_ok=True)
            for sufixo in ("", "-journal", "-wal", "-shm"):
                if os.path.exists(arquivo + sufixo):
                    try:
                        shutil.move(arquivo + sufixo, os.path.join(copia, os.path.basename(arquivo) + sufixo))
                    except OSError as exc:  # Windows: aberto em outro programa (DB Browser)
                        shutil.copy2(arquivo + sufixo, os.path.join(copia, os.path.basename(arquivo) + sufixo))
                        avisar(f"Não consegui tirar {os.path.basename(arquivo)} de sql/ ({exc}); ficou uma cópia "
                               "no backup e o original pode ser apagado quando quiser.")
            guardados.append(arquivo)
    return guardados
