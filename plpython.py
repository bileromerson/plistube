"""plpython.py: o programa principal (o único arquivo que se executa).

Este arquivo não baixa nem altera nada. Ele só mostra os comandos disponíveis
e encaminha cada um para o seu próprio arquivo em `scripts/comandos/`:

  plpython.py playlist ...  ->  scripts/comandos/playlist.py
  plpython.py download ...  ->  scripts/comandos/download.py
  plpython.py update ...    ->  scripts/comandos/update.py
  plpython.py review ...    ->  scripts/comandos/review.py
  plpython.py artists ...   ->  scripts/comandos/artists.py
  plpython.py spotify ...   ->  scripts/comandos/spotify.py
  plpython.py sync ...      ->  scripts/comandos/sync.py
  plpython.py db ...        ->  scripts/comandos/db.py   (pastas e banco SQL)

Todas as opções, validações e a ajuda de cada comando ficam no arquivo dele.
O resto do programa (download, identificação, banco, M3U) fica em `scripts/`.
"""

from __future__ import annotations

import importlib
import os
import sys

VERSAO = "3.0.0"

# Permite rodar `python /qualquer/caminho/plpython.py` de qualquer pasta.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts"))

from comandos import ORDEM  # noqa: E402


def _carregar(modulo: str):
    return importlib.import_module(f"comandos.{modulo}")


def _mapa_comandos() -> dict[str, str]:
    """Nome ou apelido digitado -> módulo em comandos/."""
    mapa: dict[str, str] = {}
    for modulo in ORDEM:
        cmd = _carregar(modulo)
        for nome in (cmd.NOME, *cmd.APELIDOS):
            mapa[nome] = modulo
    return mapa


def mostrar_menu(arquivo=None) -> None:
    linhas = [
        "uso: plpython.py COMANDO [opções do comando]",
        "",
        "Playlists do YouTube → MP3 + M3U, com revisão de metadados.",
        "O comando vem sempre primeiro; cada um tem suas próprias opções.",
        "",
        "comandos:",
    ]
    for modulo in ORDEM:
        cmd = _carregar(modulo)
        nome = cmd.NOME + (f" ({', '.join(cmd.APELIDOS)})" if cmd.APELIDOS else "")
        linhas.append(f"  {nome:<22}{cmd.RESUMO}")
        for opcoes in cmd.OPCOES.splitlines():
            linhas.append(f"  {'':<22}  {opcoes}")
    linhas += [
        "",
        "ajuda de um comando:",
        "  plpython.py help download        (ou: plpython.py download -h)",
        "",
        "exemplos:",
        "  python plpython.py download -c ./csvs -P",
        "  python plpython.py update -c ./csvs --wait-on-limit",
        "  python plpython.py review --answer",
        "  python plpython.py spotify && python plpython.py sync -y",
        "  python plpython.py db                      # pastas e banco: situação",
        "  python plpython.py db move songs1 songs    # troca a pasta e acerta banco e M3Us",
        "",
        "Os arquivos (songs/, playlists/, sql/) são criados na pasta de onde você roda o comando.",
        f"plpython {VERSAO} · plpython.py --version",
    ]
    print("\n".join(linhas), file=arquivo or sys.stdout)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    comandos = _mapa_comandos()

    if argv and argv[0] in ("--version", "-V", "version", "versao"):
        print(f"plpython {VERSAO}")
        return 0
    if not argv or argv[0] in ("help", "ajuda", "-h", "--help"):
        if len(argv) > 1 and argv[1] in comandos:
            return _carregar(comandos[argv[1]]).main(["-h"])
        mostrar_menu()
        return 0 if argv else 2

    if argv[0] not in comandos:
        # Toda ação exige um comando antes das opções: nada roda por engano.
        print(f"Comando ausente ou desconhecido: {argv[0]!r}\n", file=sys.stderr)
        print("Escreva o comando primeiro e depois as opções dele, por exemplo:", file=sys.stderr)
        print("  python plpython.py download -c csvs\n", file=sys.stderr)
        mostrar_menu(sys.stderr)
        return 2

    return _carregar(comandos[argv[0]]).main(argv[1:])


if __name__ == "__main__":
    raise SystemExit(main())
