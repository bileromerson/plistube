# Versões

O que mudou em cada versão do plpython. As datas vêm do histórico do Git.

## 3.0.0 — 02/12/2026

Banco novo, pastas que podem mudar de nome e código reorganizado. Ao atualizar, o banco antigo é
convertido sozinho: nada é baixado de novo.

### Banco de dados

- Um arquivo só, `sql/biblioteca.sqlite3`, no lugar de `downloads.sqlite3` + `musicas.sqlite3`:
  5 tabelas em vez de 9, cada dado guardado uma vez. Antes o caminho do MP3 ficava em 4 tabelas,
  a identificação em 2 cópias e a lista de miniaturas do vídeo em 5. Numa biblioteca de teste
  com 60 músicas, o banco caiu de 1,4 MB para 0,3 MB.
- Conversão automática na primeira execução, sem internet e sem mexer nos MP3. O banco novo é
  conferido antes de valer, e os antigos vão para `sql/backup/`.
- As playlists guardam o caminho do CSV e da M3U, não só o nome. CSVs com o mesmo nome em pastas
  diferentes não se misturam mais, e renomear um CSV mantém a playlist e renomeia a M3U.
- A identificação de cada música também fica dentro do MP3 (tag `PLTUBE_DADOS`): o banco pode ser
  apagado e recriado sem consultar o YouTube.
- Corrigido: depois de uma correção no `review`, o caminho antigo continuava numa das tabelas.

### Comando novo: `db`

- `db`: situação do banco, das pastas e das playlists.
- `db move ORIGEM DESTINO`: troca uma pasta ou um arquivo de lugar ou de nome (ex.: `songs1` →
  `songs`) e acerta o banco, as M3Us e os atalhos dos artistas secundários. Também acerta tudo
  depois de uma troca feita por fora (Explorer).
- `db fix`: acerta banco e M3Us quando MP3 mudaram de lugar por fora.
- `db backup`: grava a identificação em todos os MP3.
- `db create`: recria o banco a partir dos MP3 e dos CSVs, sem internet.

### M3U

- Gravação atômica (a M3U não fica pela metade se o programa cair) e cópia da versão anterior em
  `sql/m3u_backup/` antes de qualquer mudança. Sem mudança no conteúdo, a M3U não é regravada.
- `review` e `artists fix` mudam só as linhas da música corrigida, em todas as M3Us (inclusive as
  do `sync`), em vez de regravar a playlist inteira.
- O banco guarda onde fica a M3U de cada playlist do Spotify (`sync -y`).

### Segurança

- Se a pasta de músicas sumiu (renomeada por fora, disco externo desconectado), `download` e
  `update` param e explicam o que fazer, em vez de baixar tudo de novo.
- MP3 que mudaram de lugar dentro da pasta de músicas são achados pelo `[ID do vídeo]` no nome, e
  o banco e as M3Us são acertados sozinhos.

### Organização

- Só o `plpython.py` fica na pasta principal; o resto do programa foi para `scripts/` (os
  comandos, para `scripts/comandos/`).
- Removido o que nada usava: a tabela `channel_votes`, funções e constantes sem chamada e imports
  sobrando.
- `plpython.py --version`.
- Documentação do banco em `docs/BANCO.md` (substitui `EXEMPLO_BANCO_SQLITE.md`).

### Mudou o uso

- `--downloads-db` e `--metadata-db` viraram `--db` (padrão: `sql/biblioteca.sqlite3`).
- As pastas de músicas e de M3Us ficam guardadas no banco; `-s`/`-p` só são precisos na primeira
  vez (para trocar de vez, use `db move`).
- Depois da conversão, não rode uma versão antiga na mesma pasta: ela não lê o banco novo.

## 2.2.0 — 22/11/2026

Número sugerido: o main desta data não tinha versão. Reescrita feita entre 17 e 22/11/2026.

- `plpython.py` com comandos: `playlist`, `download`, `update`, `review`, `artists`, `spotify` e `sync`.
- Identificação do artista pelo código do vídeo, pelas pastas e pelo banco de artistas e pelo
  YouTube Music; o que não dá para confirmar fica `NAO_CONFIRMADO` no SQL.
- `review --answer` e `review --apply` para corrigir no terminal; banco de artistas com variações.
- Conta do Google por cookies; playlists do Spotify e sincronização das M3Us.
- Retomada do download, pausas e esperas como recomenda o yt-dlp; barra `-P` e modo `-v`.

## 2.1.0 (beta) — 20/04/2026

- Download dos CSVs, criação e sincronização das playlists e parâmetros fáceis de mudar
  (`-r`/`--row`).

## 2.0.0 — 20/04/2026

- Primeira versão estável (ainda incompleta): baixa as músicas dos CSVs de playlist do YouTube.
