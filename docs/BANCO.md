# O banco SQLite do plpython

Tudo o que o programa sabe da sua biblioteca fica num arquivo só, `sql/biblioteca.sqlite3`,
na pasta de onde você roda o `plpython.py`. O banco de artistas continua separado
(`sql/artistas.sqlite3`), para poder ser copiado para outra biblioteca.

```text
Projeto/
├── csvs/Alone.csv
├── songs/Queen/Bohemian Rhapsody [fJ9rUzIMcZQ].mp3
├── playlists/Alone.m3u
└── sql/
    ├── biblioteca.sqlite3   ← músicas, playlists, progresso e correções
    ├── artistas.sqlite3     ← nome certo de cada artista e as variações
    ├── m3u_backup/          ← cópia das M3Us antes de cada mudança
    └── backup/              ← bancos antigos ou substituídos (nada é apagado)
```

Os caminhos guardados são relativos à pasta `sql/`: o MP3 acima fica guardado como
`../songs/Queen/Bohemian Rhapsody [fJ9rUzIMcZQ].mp3`. Mover a pasta inteira do projeto (ou
copiá-la para outro computador) não quebra nada. O áudio não fica no banco.

## Cada dado guardado uma vez

Até a versão 2 eram dois arquivos (`downloads.sqlite3` e `musicas.sqlite3`) com 9 tabelas, e
os mesmos dados apareciam em vários lugares:

| Dado | Versão 2 | Versão 3 |
|---|---|---|
| caminho do MP3 | 4 tabelas (`video_cache`, `download_jobs`, `metadata_resolution`, `playlist_items`) | 1 coluna (`music_tracks.audio_path`) |
| identificação completa | 2 cópias (`metadata_resolution.result_json` e `music_tracks.metadata_json`) + partes repetidas em `source_youtube_json`, `provenance_json`, `confidence_json`, `diagnostics_json` | 1 cópia (`music_tracks.result_json`) |
| lista de ~40 miniaturas do vídeo | 5 cópias por música | só a usada (a maior), 1 vez |
| título/artista/duração de cada item de playlist | copiados em cada playlist | lidos de `music_tracks` |
| playlist | só o nome do CSV (`Rain.csv`) | caminho do CSV e da M3U |

Por causa das cópias, uma correção precisava atualizar 4 tabelas, e o `review` esquecia uma
(`download_jobs` continuava com o caminho antigo). Numa biblioteca de teste com 60 músicas, o
banco caiu de 1,4 MB para 0,3 MB.

## Tabelas

### `music_tracks`: uma linha por música (vídeo)

| Coluna | O que é |
|---|---|
| `video_key` | `youtube:<ID do vídeo>` (chave) |
| `video_id`, `source_url` | ID e link do vídeo |
| `download_status` | `PENDENTE`, `METADADOS`, `BAIXANDO`, `CONCLUIDO` ou `ERRO` |
| `attempts`, `error` | tentativas de download e o último erro |
| `audio_path` | o MP3, relativo à pasta `sql/` |
| `title`, `artists_json`, `album`, `isrc`, `duration` | os dados da música (o primeiro artista é o principal) |
| `metadata_status` | `CONFIRMADO`, `NAO_CONFIRMADO`, ou vazio se ainda não foi identificada |
| `review_note` | o que conferir |
| `result_json` | a identificação completa: de onde veio cada campo, dados do vídeo (título, canal, créditos), motivos de conferência e correções suas |

As colunas `title`, `artists_json`, `album`, `isrc` e `metadata_status` espelham o
`result_json`, para você consultar e editar no SQL (veja [Conferir no SQL](#conferir-no-sql)).

### `playlists`: uma linha por playlist

| Coluna | O que é |
|---|---|
| `name` | nome (o do CSV ou o da playlist do Spotify) |
| `source`, `source_id` | `csv` (YouTube) ou `spotify` (com o ID da playlist) |
| `csv_path`, `m3u_path` | caminho do CSV e da M3U, relativos à pasta `sql/` |
| `csv_signature`, `next_row`, `complete`, `total_rows` | progresso do CSV, para retomar de onde parou |

Com o caminho guardado:

- o `review` e o `artists fix` acertam a M3U certa, mesmo que ela tenha sido criada com `-p`;
- dois CSVs com o mesmo nome em pastas diferentes (`csvs/Rain.csv` e `csvs/OTHER/Rain.csv`)
  não se misturam mais;
- renomear ou mover um CSV (`songs1.csv` → `songs.csv`) mantém a playlist e o progresso, e a
  M3U é renomeada junto (`songs1.m3u` → `songs.m3u`).

### `playlist_items`: a ordem das músicas de cada playlist

Só `playlist_id`, `position` (linha do CSV, a primeira é 0) e `video_key`. Título, artistas,
duração e caminho vêm de `music_tracks`, então nunca ficam desatualizados.

### `correcoes_artistas` e `info`

`correcoes_artistas` guarda as correções de artista do `review --answer` que valem para outras
faixas (`review --apply`). `info` guarda a versão do banco, as pastas da biblioteca (músicas e
M3Us, que o `db move` troca) e de onde o banco foi convertido.

## Conversão automática da versão 2

Na primeira vez que qualquer comando abre o banco, se existirem `sql/downloads.sqlite3` e
`sql/musicas.sqlite3` (ou o antigo `pltube_state.sqlite3`), eles são convertidos:

- sem internet e sem baixar nem mexer em nenhum MP3;
- o banco novo é montado num arquivo temporário e conferido (número de músicas,
  identificações, itens e correções); só então ele vira o oficial;
- os bancos antigos vão para `sql/backup/antes-da-versao-3-<data>/`: nada é apagado;
- quando o mesmo caminho aparece diferente em tabelas diferentes, vale o que existe no disco;
- o CSV de cada playlist, que antes era guardado só pelo nome, é procurado em `csvs/` e nas
  subpastas (pelo nome e pelo tamanho/data); a M3U, em `playlists/`;
- o que você confirmou no SQL e ainda não tinha sido aplicado continua valendo;
- os status antigos (`RESOLVIDO`, `OBSERVAR`, `PENDENTE`) viram `CONFIRMADO`/`NAO_CONFIRMADO`.

Se algo der errado, a conversão para sem criar o banco novo e sem tocar nos antigos.
Depois de convertido, não rode uma versão antiga do programa na mesma pasta: ela não lê o
banco novo e criaria os arquivos antigos de novo (vazios).

## A identificação também fica no MP3

Toda vez que o programa grava as tags de um MP3 (download, update, review, artists fix), ele
guarda também a identificação inteira numa tag `PLTUBE_DADOS` (um JSON de uns 2 KB). Com
isso o banco pode ser apagado e recriado sem consultar o YouTube:

```bash
python plpython.py db backup -y   # uma vez, com o banco atual: grava a tag em todos os MP3
python plpython.py db create -y   # recria sql/biblioteca.sqlite3 pelos MP3 e pelos CSVs
```

O `db create` lê os MP3 que têm `[ID do vídeo]` no nome e os CSVs de `csvs/` (e subpastas). Uma
música com a tag volta exatamente como estava; sem a tag, ela é identificada de novo pelas
outras tags e pela pasta, também sem internet. As músicas dos CSVs que não estão no disco
ficam `PENDENTE`, para o próximo download. O banco anterior vai para `sql/backup/`, e as M3Us e
os MP3 não são mexidos. Ficam de fora só as falhas de download (que são tentadas de novo) e as
correções de artista guardadas para o `review --apply`.

## Conferir no SQL

Com o [DB Browser for SQLite](https://sqlitebrowser.org/), o `sqlite3` ou
`python plpython.py review --sql "SELECT ..."` (somente leitura):

```sql
-- o que falta conferir
SELECT video_id, artists_json, title, review_note FROM music_tracks WHERE metadata_status = 'NAO_CONFIRMADO';

-- está certo: confirme
UPDATE music_tracks SET metadata_status = 'CONFIRMADO' WHERE video_id = 'UG1HUOyL9IA';

-- está errado: corrija e confirme
UPDATE music_tracks SET artists_json = '["Artista Certo"]', title = 'Música', metadata_status = 'CONFIRMADO'
 WHERE video_id = 'UG1HUOyL9IA';

-- playlists e onde estão os arquivos
SELECT name, source, csv_path, m3u_path, complete FROM playlists;

-- as músicas de uma playlist, na ordem
SELECT i.position, t.title, t.artists_json, t.audio_path
  FROM playlist_items i JOIN music_tracks t ON t.video_key = i.video_key
 WHERE i.playlist_id = (SELECT id FROM playlists WHERE name = 'Alone') ORDER BY i.position;

-- downloads que falharam
SELECT video_id, source_url, error FROM music_tracks WHERE download_status = 'ERRO';
```

O que você confirmar no SQL vale na próxima execução de qualquer comando; o `update` então
move o MP3 para a pasta certa e regrava as tags. Para ver o JSON completo de uma música:

```python
import json, sqlite3

con = sqlite3.connect("sql/biblioteca.sqlite3")
linha = con.execute("SELECT result_json FROM music_tracks WHERE video_id = ?", ("UG1HUOyL9IA",)).fetchone()
print(json.dumps(json.loads(linha[0]), ensure_ascii=False, indent=2))
```
