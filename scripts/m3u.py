"""M3U: ler, gravar e corrigir playlists sem estragar o que já está nelas.

- Gravação atômica: escreve num arquivo temporário e só no fim troca pelo verdadeiro.
  Se o programa cair no meio, a M3U antiga continua inteira.
- Só grava quando o conteúdo muda de verdade, e antes guarda a versão anterior em
  sql/m3u_backup/<data-hora>/ (uma pasta por execução).
- Correções (MP3 movido, artista corrigido, pasta renomeada) trocam só as linhas
  daquela música, em todas as M3Us. A ordem, as outras músicas e o que o `sync`
  colocou ficam como estão.
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
import time
from typing import Callable, Iterable

# Onde guardar a cópia das M3Us antes de mudá-las (definido ao abrir o banco).
PASTA_BACKUP = ""
_PASTA_DESTA_EXECUCAO = ""
_COPIADAS: set[str] = set()

_ID_DO_VIDEO = re.compile(r" \[([A-Za-z0-9_-]{6,20})\]\.mp3$", re.IGNORECASE)
_URL = re.compile(r"^[a-z][a-z0-9+.-]*://", re.IGNORECASE)


def chave(caminho: str) -> str:
    """Forma comparável de um caminho (no Windows, sem diferença de maiúsculas)."""
    return os.path.normcase(os.path.abspath(caminho))


def id_do_video(caminho: str) -> str:
    """O ID do YouTube no nome do arquivo: "Música [abc123XYZ_-].mp3" → "abc123XYZ_-"."""
    achado = _ID_DO_VIDEO.search(os.path.basename(caminho or ""))
    return achado.group(1) if achado else ""


def ler(arquivo: str) -> list[str]:
    with open(arquivo, encoding="utf-8-sig", errors="replace") as handle:
        return handle.read().splitlines()


def caminho_da_linha(linha: str, pasta: str) -> str:
    alvo = linha.strip()
    if os.sep == "/":
        alvo = alvo.replace("\\", "/")  # M3U feita no Windows
    return os.path.normpath(alvo if os.path.isabs(alvo) else os.path.join(pasta, alvo))


def entradas(linhas: list[str], pasta: str) -> list[tuple[int, int | None, str]]:
    """As músicas da M3U: (linha do caminho, linha do #EXTINF dela ou None, caminho absoluto)."""
    saida: list[tuple[int, int | None, str]] = []
    extinf: int | None = None
    for indice, bruta in enumerate(linhas):
        linha = bruta.strip()
        if not linha:
            continue
        if linha.startswith("#"):
            if linha.upper().startswith("#EXTINF"):
                extinf = indice
            continue
        if not _URL.match(linha):  # links (http://...) não são arquivos da biblioteca
            saida.append((indice, extinf, caminho_da_linha(linha, pasta)))
        extinf = None
    return saida


def linha_para(caminho: str, pasta_m3u: str, absoluto: bool = False) -> str:
    """Como escrever o caminho do MP3 dentro de uma M3U que está em `pasta_m3u`."""
    if absoluto:
        return os.path.abspath(caminho)
    try:
        return os.path.relpath(caminho, start=pasta_m3u)
    except ValueError:  # outro disco no Windows
        return os.path.abspath(caminho)


def extinf(duracao, artistas: str, titulo: str) -> str:
    """#EXTINF no mesmo formato de sempre (duração, "Artistas - Título")."""
    try:
        segundos = float(duracao or 0)
    except (TypeError, ValueError):
        segundos = 0.0
    return f"#EXTINF:{segundos:g},{artistas} - {titulo}"


def _guardar_copia(arquivo: str) -> None:
    """Cópia da M3U como estava antes desta execução (só a primeira vez que ela muda)."""
    global _PASTA_DESTA_EXECUCAO
    k = chave(arquivo)
    if not PASTA_BACKUP or k in _COPIADAS or not os.path.isfile(arquivo):
        return
    if not _PASTA_DESTA_EXECUCAO:
        _PASTA_DESTA_EXECUCAO = os.path.join(PASTA_BACKUP, time.strftime("%Y%m%d-%H%M%S"))
    os.makedirs(_PASTA_DESTA_EXECUCAO, exist_ok=True)
    destino = os.path.join(_PASTA_DESTA_EXECUCAO, os.path.basename(arquivo))
    base, extensao = os.path.splitext(destino)
    numero = 2
    while os.path.exists(destino):  # mesmo nome vindo de outra pasta
        destino, numero = f"{base} ({numero}){extensao}", numero + 1
    shutil.copy2(arquivo, destino)
    _COPIADAS.add(k)


def pasta_das_copias() -> str:
    return _PASTA_DESTA_EXECUCAO


def gravar(arquivo: str, linhas: list[str]) -> bool:
    """Grava a M3U se o conteúdo mudou. Atômico; guarda a versão anterior. True se gravou."""
    texto = "\n".join(linhas) + "\n"
    try:
        with open(arquivo, encoding="utf-8-sig", errors="replace") as handle:
            if handle.read() == texto:
                return False
    except FileNotFoundError:
        pass
    pasta = os.path.dirname(os.path.abspath(arquivo))
    os.makedirs(pasta, exist_ok=True)
    _guardar_copia(arquivo)
    descritor, temporario = tempfile.mkstemp(prefix=".m3u-", suffix=".tmp", dir=pasta)
    try:
        with os.fdopen(descritor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(texto)
        try:
            os.replace(temporario, arquivo)
        except PermissionError:
            # Windows: um player com a M3U aberta impede a troca; grava por cima.
            with open(arquivo, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(texto)
            os.unlink(temporario)
    except BaseException:
        try:
            os.unlink(temporario)
        except OSError:
            pass
        raise
    return True


def escrever_playlist(arquivo: str, itens: Iterable[tuple[str, str, float, str]], append: bool = False) -> bool:
    """M3U de uma playlist do YouTube (CSV): itens = (título, artistas, duração, caminho do MP3).

    Sem `append`, a M3U fica igual ao CSV. Com `append`, só entram as músicas que ainda
    não estão nela (o resto da M3U fica como está)."""
    pasta = os.path.dirname(os.path.abspath(arquivo))
    linhas: list[str] = []
    presentes: set[str] = set()
    if append and os.path.isfile(arquivo):
        linhas = [linha for linha in ler(arquivo)]
        while linhas and not linhas[-1].strip():
            linhas.pop()
        presentes = {chave(caminho) for _, _, caminho in entradas(linhas, pasta)}
    if not linhas:
        linhas = ["#EXTM3U"]
    for titulo, artistas, duracao, caminho in itens:
        if append and chave(caminho) in presentes:
            continue
        linhas += [extinf(duracao, artistas, titulo), linha_para(caminho, pasta)]
        presentes.add(chave(caminho))
    return gravar(arquivo, linhas)


def arquivos(pastas: Iterable[str]) -> list[str]:
    """As M3Us dessas pastas, sem repetir."""
    vistos: set[str] = set()
    saida: list[str] = []
    for pasta in pastas:
        if not pasta or not os.path.isdir(pasta):
            continue
        for nome in sorted(os.listdir(pasta)):
            caminho = os.path.join(pasta, nome)
            if nome.startswith(".") or not nome.lower().endswith((".m3u", ".m3u8")) or not os.path.isfile(caminho):
                continue
            if chave(caminho) not in vistos:
                vistos.add(chave(caminho))
                saida.append(caminho)
    return saida


def trocar(lista: Iterable[str], trocas: dict[str, tuple[str, str | None]], aplicar: bool = True) -> dict[str, int]:
    """Troca só as linhas destas músicas, em todas as M3Us da lista.

    trocas = {chave(caminho antigo): (caminho novo, #EXTINF novo ou None)}.
    Devolve {M3U: quantas músicas mudaram}."""
    mudadas: dict[str, int] = {}
    if not trocas:
        return mudadas
    for arquivo in lista:
        try:
            linhas = ler(arquivo)
        except OSError:
            continue
        pasta = os.path.dirname(os.path.abspath(arquivo))
        quantas = 0
        for indice, indice_extinf, caminho in entradas(linhas, pasta):
            troca = trocas.get(chave(caminho))
            if not troca:
                continue
            novo, extinf_novo = troca
            mudou = False
            if chave(novo) != chave(caminho):
                original = linhas[indice].strip()
                linhas[indice] = linha_para(novo, pasta, absoluto=os.path.isabs(original))
                mudou = True
            if extinf_novo and indice_extinf is not None and linhas[indice_extinf].strip() != extinf_novo:
                linhas[indice_extinf] = extinf_novo
                mudou = True
            quantas += mudou
        if quantas:
            mudadas[arquivo] = quantas
            if aplicar:
                gravar(arquivo, linhas)
    return mudadas


def reescrever(arquivo: str, traduzir: Callable[[str], str | None], pasta_antes: str = "",
               aplicar: bool = True) -> int:
    """Passa cada música da M3U por traduzir(caminho) → caminho novo (ou None = não muda).

    `pasta_antes`: onde a M3U estava, se ela mesma mudou de pasta (os caminhos relativos
    são lidos a partir de lá e escritos a partir de onde ela está agora)."""
    try:
        linhas = ler(arquivo)
    except OSError:
        return 0
    pasta_agora = os.path.dirname(os.path.abspath(arquivo))
    base = pasta_antes or pasta_agora
    quantas = 0
    for indice, _, caminho in entradas(linhas, base):
        novo = traduzir(caminho) or caminho
        if not pasta_antes and chave(novo) == chave(caminho):
            continue
        original = linhas[indice].strip()
        nova = linha_para(novo, pasta_agora, absoluto=os.path.isabs(original))
        if nova != original:
            linhas[indice] = nova
            quantas += 1
    if quantas and aplicar:
        gravar(arquivo, linhas)
    return quantas


def reparar(lista: Iterable[str], indice: dict[str, str], aplicar: bool = True) -> dict[str, int]:
    """Linhas que apontam para um MP3 que não existe mais: se o mesmo vídeo ([ID] no nome
    do arquivo) está em outro lugar da biblioteca, a linha passa a apontar para ele."""
    mudadas: dict[str, int] = {}
    for arquivo in lista:
        def traduzir(caminho: str) -> str | None:
            if os.path.exists(caminho):
                return None
            novo = indice.get(id_do_video(caminho))
            return novo if novo and os.path.isfile(novo) else None

        quantas = reescrever(arquivo, traduzir, aplicar=aplicar)
        if quantas:
            mudadas[arquivo] = quantas
    return mudadas
