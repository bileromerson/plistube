"""Banco único (sql/biblioteca.sqlite3): conversão dos bancos antigos, M3U, playlists com
caminho, troca de pastas (db move), reparo e recriação do banco sem internet.

Nada aqui usa a internet: o YouTube e o YouTube Music são trocados por versões falsas que
falham o teste se forem chamadas. As partes que precisam ler/gravar tags de MP3 só rodam
com o mutagen instalado (pip install -r requirements.txt).
"""

import contextlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

import banco  # noqa: E402
import m3u  # noqa: E402

try:
    import mutagen.id3  # noqa: F401
    TEM_MUTAGEN = True
except ImportError:
    TEM_MUTAGEN = False

# Esquema dos bancos da versão 2 (copiado do pltube.py antigo).
ESQUEMA_DOWNLOADS_V2 = """
CREATE TABLE video_cache (video_key TEXT PRIMARY KEY, video_id TEXT NOT NULL DEFAULT '', source_url TEXT NOT NULL,
    status TEXT NOT NULL, title TEXT NOT NULL DEFAULT '', artists_json TEXT NOT NULL DEFAULT '[]',
    duration REAL NOT NULL DEFAULT 0, path TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '');
CREATE TABLE download_jobs (video_key TEXT PRIMARY KEY, video_id TEXT NOT NULL DEFAULT '', source_url TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDENTE', attempts INTEGER NOT NULL DEFAULT 0, audio_path TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE csv_progress (csv_path TEXT PRIMARY KEY, signature TEXT NOT NULL, next_row INTEGER NOT NULL DEFAULT 0,
    complete INTEGER NOT NULL DEFAULT 0, total_rows INTEGER NOT NULL DEFAULT 0);
CREATE TABLE playlist_items (csv_path TEXT NOT NULL, row_index INTEGER NOT NULL, video_key TEXT NOT NULL,
    title TEXT NOT NULL, artist TEXT NOT NULL, duration REAL NOT NULL, path TEXT NOT NULL,
    PRIMARY KEY (csv_path, row_index));
CREATE TABLE migration_log (source_path TEXT PRIMARY KEY, migrated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
"""
ESQUEMA_MUSICAS_V2 = """
CREATE TABLE metadata_resolution (video_key TEXT PRIMARY KEY, video_id TEXT NOT NULL DEFAULT '', status TEXT NOT NULL,
    result_json TEXT NOT NULL, audio_path TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE music_tracks (video_key TEXT PRIMARY KEY, video_id TEXT NOT NULL DEFAULT '', title TEXT NOT NULL DEFAULT '',
    artists_json TEXT NOT NULL DEFAULT '[]', album TEXT NOT NULL DEFAULT '', isrc TEXT NOT NULL DEFAULT '',
    duration REAL NOT NULL DEFAULT 0, thumbnail_url TEXT NOT NULL DEFAULT '', cover_url TEXT NOT NULL DEFAULT '',
    metadata_status TEXT NOT NULL DEFAULT 'PROVISORIO', source_youtube_json TEXT NOT NULL DEFAULT '{}',
    provenance_json TEXT NOT NULL DEFAULT '{}', confidence_json TEXT NOT NULL DEFAULT '{}',
    diagnostics_json TEXT NOT NULL DEFAULT '{}', metadata_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, review_note TEXT NOT NULL DEFAULT '');
CREATE TABLE correcoes_artistas (chave TEXT NOT NULL, de_json TEXT NOT NULL, para_json TEXT NOT NULL,
    video_key TEXT NOT NULL, canal TEXT NOT NULL DEFAULT '', criada_em TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (chave, video_key));
CREATE TABLE channel_votes (channel_key TEXT NOT NULL, video_key TEXT NOT NULL, channel_name TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL, artist TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (channel_key, video_key));
"""


def miniaturas(video_id):
    return [{"url": f"https://i.ytimg.com/vi/{video_id}/{n}.jpg", "width": 100 + n, "height": 50 + n} for n in range(40)]


def resultado(video_id, titulo, artistas, status="CONFIRMADO", **extra):
    meta = {"id": video_id, "title": titulo, "artists": artistas, "artist": artistas[0], "album": extra.get("album", ""),
            "isrc": "", "duration": 200.0, "thumbnail_url": miniaturas(video_id)[-1]["url"],
            "thumbnails": miniaturas(video_id)}
    return {"video_id": video_id, "status": status, "metadata": meta,
            "provenance": {"title": "youtube_music", "artists": "youtube_music"},
            "confidence": {"title": "confirmada", "artists": "confirmada"}, "pending_reasons": [],
            "observations": extra.get("observations", []),
            "source_youtube": {"video_title": f"{artistas[0]} - {titulo}", "uploader": "Canal", "artists": [],
                               "thumbnails": miniaturas(video_id), "thumbnail_url": miniaturas(video_id)[-1]["url"]}}


def escrever(caminho, conteudo=b"audio"):
    os.makedirs(os.path.dirname(caminho), exist_ok=True)
    with open(caminho, "wb" if isinstance(conteudo, bytes) else "w", **({} if isinstance(conteudo, bytes) else
                                                                          {"encoding": "utf-8", "newline": ""})) as f:
        f.write(conteudo)


def csv_de(*video_ids):
    linhas = ["#,title,videoUrl,videoId,publishedAt,position"]
    for posicao, video_id in enumerate(video_ids):
        linhas.append(f"{posicao + 1},Musica,https://www.youtube.com/watch?v={video_id}&list=PLx&index={posicao + 1},"
                      f"{video_id},2024,{posicao}")
    return "\r\n".join(linhas) + "\r\n"


class Pasta(unittest.TestCase):
    """Cada teste roda numa pasta de projeto nova (csvs/, songs/, playlists/, sql/)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.raiz = os.path.realpath(self.tmp.name)
        anterior = os.getcwd()
        os.chdir(self.raiz)
        self.addCleanup(os.chdir, anterior)
        m3u.PASTA_BACKUP, m3u._PASTA_DESTA_EXECUCAO = "", ""
        m3u._COPIADAS.clear()

    def p(self, *partes):
        return os.path.join(self.raiz, *partes)


class TestConversao(Pasta):
    def montar_v2(self):
        """Biblioteca da versão 2: dois bancos, caminhos repetidos e CSV guardado só pelo nome."""
        a, b, c, d = "aaaaaaaaaaa", "bbbbbbbbbbb", "ccccccccccc", "ddddddddddd"
        escrever(self.p("songs", "Queen", f"Song A [{a}].mp3"))
        escrever(self.p("songs", "Canal", f"Song B [{b}].mp3"))
        escrever(self.p("songs", "Muse", f"Song D [{d}].mp3"))
        escrever(self.p("csvs", "Alone.csv"), csv_de(a, b))
        escrever(self.p("csvs", "OTHER", "Rain.csv"), csv_de(d, c))
        escrever(self.p("playlists", "Alone.m3u"), "#EXTM3U\n#EXTINF:200,Queen - Song A\n../songs/Queen/Song A [aaaaaaaaaaa].mp3\n")
        os.makedirs(self.p("sql"))
        dl = sqlite3.connect(self.p("sql", "downloads.sqlite3"))
        dl.executescript(ESQUEMA_DOWNLOADS_V2)
        mu = sqlite3.connect(self.p("sql", "musicas.sqlite3"))
        mu.executescript(ESQUEMA_MUSICAS_V2)
        caminho = {a: "../songs/Queen/Song A [aaaaaaaaaaa].mp3", b: "../songs/Canal/Song B [bbbbbbbbbbb].mp3",
                   d: "../songs/Muse/Song D [ddddddddddd].mp3"}
        for vid, titulo, artistas, status in ((a, "Song A", ["Queen"], "CONFIRMADO"), (b, "Song B", ["Canal"], "NAO_CONFIRMADO"),
                                              (d, "Song D", ["Muse"], "RESOLVIDO")):
            r = resultado(vid, titulo, artistas, status)
            dl.execute("INSERT INTO video_cache VALUES (?, ?, ?, 'complete', ?, ?, 200, ?, '')",
                       (f"youtube:{vid}", vid, f"https://youtu.be/{vid}", titulo, json.dumps(artistas), caminho[vid]))
            # O review antigo movia o MP3 e não atualizava download_jobs (o caminho ficava velho).
            velho = "../songs/Velha/Song A [aaaaaaaaaaa].mp3" if vid == a else caminho[vid]
            dl.execute("INSERT INTO download_jobs (video_key, video_id, source_url, status, attempts, audio_path) "
                       "VALUES (?, ?, ?, 'CONCLUIDO', 1, ?)", (f"youtube:{vid}", vid, f"https://youtu.be/{vid}", velho))
            mu.execute("INSERT INTO metadata_resolution (video_key, video_id, status, result_json, audio_path) "
                       "VALUES (?, ?, ?, ?, ?)", (f"youtube:{vid}", vid, status, json.dumps(r), caminho[vid]))
            mu.execute("INSERT INTO music_tracks (video_key, video_id, title, artists_json, metadata_status, metadata_json, "
                       "source_youtube_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
                       (f"youtube:{vid}", vid, titulo, json.dumps(artistas), status, json.dumps(r),
                        json.dumps(r["source_youtube"])))
        # Confirmado à mão no SQL (README antigo) e o programa ainda não rodou depois.
        mu.execute("UPDATE music_tracks SET metadata_status = 'CONFIRMADO', title = 'Pelo SQL', "
                   "artists_json = '[\"Artista Certo\"]' WHERE video_key = ?", (f"youtube:{b}",))
        # Download que falhou: só os dados do YouTube, sem identificação.
        dl.execute("INSERT INTO video_cache VALUES (?, ?, ?, 'failed', 'Song C', '[\"X\"]', 210, '', 'sem áudio')",
                   (f"youtube:{c}", c, f"https://youtu.be/{c}"))
        dl.execute("INSERT INTO download_jobs (video_key, video_id, source_url, status, error) VALUES (?, ?, ?, 'ERRO', 'sem áudio')",
                   (f"youtube:{c}", c, f"https://youtu.be/{c}"))
        for chave, linha, vid in (("Alone.csv", 0, a), ("Alone.csv", 1, b), ("Rain.csv", 0, d)):
            dl.execute("INSERT INTO playlist_items VALUES (?, ?, ?, 'x', 'y', 200, ?)", (chave, linha, f"youtube:{vid}", caminho[vid]))
        dl.execute("INSERT INTO csv_progress VALUES ('Alone.csv', ?, 2, 1, 2)", (banco.assinatura_csv(self.p("csvs", "Alone.csv")),))
        dl.execute("INSERT INTO csv_progress VALUES ('Rain.csv', ?, 2, 1, 2)",
                   (banco.assinatura_csv(self.p("csvs", "OTHER", "Rain.csv")),))
        mu.execute("INSERT INTO correcoes_artistas (chave, de_json, para_json, video_key) VALUES ('canal', '[\"Canal\"]', "
                   "'[\"Artista Certo\"]', ?)", (f"youtube:{b}",))
        for con in (dl, mu):
            con.commit()
            con.close()
        return a, b, c, d

    def abrir(self):
        with contextlib.redirect_stdout(io.StringIO()):
            return banco.abrir(self.p("sql", "biblioteca.sqlite3"))

    def test_converte_sem_perder_nada_e_guarda_os_antigos(self):
        a, b, c, d = self.montar_v2()
        con = self.abrir()
        self.addCleanup(con.close)
        self.assertFalse(os.path.exists(self.p("sql", "downloads.sqlite3")))
        backup = [n for n in os.listdir(self.p("sql", "backup")) if n.startswith("antes-da-versao-3")]
        self.assertEqual(sorted(os.listdir(self.p("sql", "backup", backup[0]))), ["downloads.sqlite3", "musicas.sqlite3"])
        self.assertEqual(con.execute("SELECT COUNT(*) FROM music_tracks").fetchone()[0], 4)
        self.assertEqual(con.execute("SELECT COUNT(*) FROM playlist_items").fetchone()[0], 3)
        self.assertEqual(con.execute("SELECT COUNT(*) FROM correcoes_artistas").fetchone()[0], 1)

        faixa = banco.ler_faixa(con, f"youtube:{a}")  # o caminho que existe vence o velho
        self.assertEqual(faixa["audio_path"], self.p("songs", "Queen", f"Song A [{a}].mp3"))
        self.assertEqual(faixa["download_status"], banco.CONCLUIDO)
        self.assertNotIn("thumbnails", faixa["result"]["metadata"])  # a lista de ~40 miniaturas sai...
        self.assertEqual(len(faixa["result"]["source_youtube"]["thumbnails"]), 1)  # ...fica a usada
        self.assertEqual(faixa["result"]["metadata"]["thumbnail_url"], miniaturas(a)[-1]["url"])

        confirmada = banco.ler_faixa(con, f"youtube:{b}")  # confirmação feita no SQL vale
        self.assertEqual((confirmada["metadata_status"], confirmada["title"], confirmada["artists"]),
                         ("CONFIRMADO", "Pelo SQL", ["Artista Certo"]))
        self.assertEqual(confirmada["result"]["status"], "CONFIRMADO")
        self.assertEqual(confirmada["result"]["manual_review"]["via"], "sql")

        falhou = banco.ler_faixa(con, f"youtube:{c}")
        self.assertEqual((falhou["download_status"], falhou["metadata_status"], falhou["title"]), ("ERRO", "", "Song C"))
        self.assertEqual(banco.ler_faixa(con, f"youtube:{d}")["metadata_status"], "CONFIRMADO")  # RESOLVIDO antigo

        playlists = {l["name"]: dict(l) for l in con.execute("SELECT * FROM playlists")}
        self.assertEqual(playlists["Alone"]["csv_path"], "../csvs/Alone.csv")
        self.assertEqual(playlists["Rain"]["csv_path"], "../csvs/OTHER/Rain.csv")  # antes: só o nome
        self.assertEqual(playlists["Alone"]["m3u_path"], "../playlists/Alone.m3u")
        self.assertEqual(banco.pasta_guardada(con, "musicas"), self.p("songs"))

    def test_converte_uma_vez_so(self):
        self.montar_v2()
        self.abrir().close()
        con = self.abrir()
        self.addCleanup(con.close)
        self.assertEqual(con.execute("SELECT COUNT(*) FROM music_tracks").fetchone()[0], 4)
        self.assertEqual(len(os.listdir(self.p("sql", "backup"))), 1)

    def test_falha_na_conversao_nao_cria_banco_nem_mexe_nos_antigos(self):
        self.montar_v2()
        with open(self.p("sql", "musicas.sqlite3"), "wb") as f:
            f.write(b"isto nao e um banco" * 100)
        with self.assertRaises(sqlite3.DatabaseError), contextlib.redirect_stdout(io.StringIO()):
            banco.abrir(self.p("sql", "biblioteca.sqlite3"))
        self.assertFalse(os.path.exists(self.p("sql", "biblioteca.sqlite3")))
        self.assertTrue(os.path.isfile(self.p("sql", "downloads.sqlite3")))
        self.assertFalse(os.path.exists(self.p("sql", "backup")))

    def test_recusa_abrir_banco_antigo_como_se_fosse_novo(self):
        self.montar_v2()
        with self.assertRaises(RuntimeError):
            banco.abrir(self.p("sql", "downloads.sqlite3"), converter=False)


class TestM3U(Pasta):
    def test_mesmo_formato_de_antes_e_nao_regrava_sem_mudanca(self):
        arquivo = self.p("playlists", "Rock.m3u")
        musica = self.p("songs", "A", "T [abcdefghijk].mp3")
        self.assertTrue(m3u.escrever_playlist(arquivo, [("T", "A, B", 215.0, musica)]))
        with open(arquivo, encoding="utf-8") as f:
            self.assertEqual(f.read(), "#EXTM3U\n#EXTINF:215,A, B - T\n" + os.path.join("..", "songs", "A", "T [abcdefghijk].mp3") + "\n")
        self.assertFalse(m3u.escrever_playlist(arquivo, [("T", "A, B", 215.0, musica)]))

    def test_trocar_muda_so_a_linha_da_musica_e_guarda_copia(self):
        m3u.PASTA_BACKUP = self.p("sql", "m3u_backup")
        arquivo = self.p("playlists", "Mix.m3u")
        outra = self.p("songs", "Outro", "Fica [zzzzzzzzzzz].mp3")
        escrever(arquivo, "#EXTM3U\n#PLAYLIST:Mix\n#EXTINF:100,Velho - Musica\n../songs/Velho/Musica [abcdefghijk].mp3\n"
                          f"#EXTINF:90,Outro - Fica\n{outra}\n")
        novo = self.p("songs", "Novo", "Musica [abcdefghijk].mp3")
        mudou = m3u.trocar([arquivo], {m3u.chave(self.p("songs", "Velho", "Musica [abcdefghijk].mp3")):
                                       (novo, "#EXTINF:100,Novo - Musica")})
        self.assertEqual(mudou, {arquivo: 1})
        with open(arquivo, encoding="utf-8") as f:
            linhas = f.read().splitlines()
        self.assertEqual(linhas, ["#EXTM3U", "#PLAYLIST:Mix", "#EXTINF:100,Novo - Musica",
                                  os.path.join("..", "songs", "Novo", "Musica [abcdefghijk].mp3"),
                                  "#EXTINF:90,Outro - Fica", outra])  # a outra continua absoluta
        copias = os.listdir(m3u.pasta_das_copias())
        self.assertEqual(copias, ["Mix.m3u"])

    def test_m3u_movida_para_outra_profundidade(self):
        arquivo = self.p("listas", "m3u", "Mix.m3u")
        escrever(arquivo, "#EXTM3U\n../songs/A/x [abcdefghijk].mp3\n")
        n = m3u.reescrever(arquivo, lambda c: None, pasta_antes=self.p("playlists"))
        self.assertEqual(n, 1)
        with open(arquivo, encoding="utf-8") as f:
            self.assertIn(os.path.join("..", "..", "songs", "A", "x [abcdefghijk].mp3"), f.read())

    def test_reparar_pelo_id_do_video(self):
        arquivo = self.p("playlists", "Mix.m3u")
        escrever(arquivo, "#EXTM3U\n../songs1/A/x [abcdefghijk].mp3\nhttp://radio.exemplo/stream\n")
        real = self.p("songs", "A", "x [abcdefghijk].mp3")
        escrever(real)
        self.assertEqual(m3u.reparar([arquivo], {"abcdefghijk": real}), {arquivo: 1})
        with open(arquivo, encoding="utf-8") as f:
            self.assertEqual(f.read().splitlines()[1:], [os.path.join("..", "songs", "A", "x [abcdefghijk].mp3"),
                                                          "http://radio.exemplo/stream"])


class TestPlaylists(Pasta):
    def setUp(self):
        super().setUp()
        with contextlib.redirect_stdout(io.StringIO()):
            self.con = banco.abrir(self.p("sql", "biblioteca.sqlite3"))
        self.addCleanup(self.con.close)

    def test_guarda_o_caminho_do_csv_e_da_m3u(self):
        escrever(self.p("csvs", "OTHER", "Rain.csv"), csv_de("aaaaaaaaaaa"))
        p = banco.playlist_do_csv(self.con, self.p("csvs", "OTHER", "Rain.csv"), "1:1", self.p("playlists", "Rain.m3u"))
        linha = self.con.execute("SELECT csv_path, m3u_path FROM playlists WHERE id = ?", (p["id"],)).fetchone()
        self.assertEqual(tuple(linha), ("../csvs/OTHER/Rain.csv",
                                        "../playlists/Rain.m3u"))
        self.assertEqual(p["m3u"], self.p("playlists", "Rain.m3u"))

    def test_csv_renomeado_mantem_a_playlist_e_renomeia_a_m3u(self):
        escrever(self.p("csvs", "songs1.csv"), csv_de("aaaaaaaaaaa"))
        assinatura = banco.assinatura_csv(self.p("csvs", "songs1.csv"))
        p = banco.playlist_do_csv(self.con, self.p("csvs", "songs1.csv"), assinatura, self.p("playlists", "songs1.m3u"))
        banco.salvar_progresso(self.con, p["id"], assinatura, 1, True, 1)
        escrever(self.p("playlists", "songs1.m3u"), "#EXTM3U\n")
        os.rename(self.p("csvs", "songs1.csv"), self.p("csvs", "songs.csv"))
        with contextlib.redirect_stdout(io.StringIO()):
            novo = banco.playlist_do_csv(self.con, self.p("csvs", "songs.csv"), banco.assinatura_csv(self.p("csvs", "songs.csv")),
                                         self.p("playlists", "songs.m3u"))
        self.assertEqual((novo["id"], novo["name"], novo["complete"]), (p["id"], "songs", True))
        self.assertTrue(os.path.isfile(self.p("playlists", "songs.m3u")))
        self.assertFalse(os.path.exists(self.p("playlists", "songs1.m3u")))
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM playlists").fetchone()[0], 1)

    def test_m3u_fica_onde_esta_e_so_muda_com_p(self):
        escrever(self.p("csvs", "Rock.csv"), csv_de("aaaaaaaaaaa"))
        banco.playlist_do_csv(self.con, self.p("csvs", "Rock.csv"), "1:1", self.p("m3u", "Rock.m3u"))
        depois = banco.playlist_do_csv(self.con, self.p("csvs", "Rock.csv"), "1:1", self.p("playlists", "Rock.m3u"))
        self.assertEqual(depois["m3u"], self.p("m3u", "Rock.m3u"))  # review/update sem -p: a guardada
        with contextlib.redirect_stdout(io.StringIO()):
            explicita = banco.playlist_do_csv(self.con, self.p("csvs", "Rock.csv"), "1:1",
                                              self.p("playlists", "Rock.m3u"), m3u_explicita=True)
        self.assertEqual(explicita["m3u"], self.p("playlists", "Rock.m3u"))

    def test_caminho_num_lugar_so_e_itens_sem_copia(self):
        musica = self.p("songs", "A", "x [aaaaaaaaaaa].mp3")
        escrever(musica)
        escrever(self.p("csvs", "Rock.csv"), csv_de("aaaaaaaaaaa"))
        banco.registrar_download(self.con, "youtube:aaaaaaaaaaa", "u", banco.CONCLUIDO, path=musica)
        banco.salvar_resolucao(self.con, "youtube:aaaaaaaaaaa", resultado("aaaaaaaaaaa", "x", ["A"]), musica)
        p = banco.playlist_do_csv(self.con, self.p("csvs", "Rock.csv"), "1:1", self.p("playlists", "Rock.m3u"))
        banco.salvar_item(self.con, p["id"], 0, "youtube:aaaaaaaaaaa")
        novo = self.p("songs", "B", "x [aaaaaaaaaaa].mp3")
        banco.mudar_caminho(self.con, "youtube:aaaaaaaaaaa", novo)
        self.assertEqual(banco.itens_da_playlist(self.con, p["id"]), [("x", "A", 200.0, novo)])
        colunas = {l[1] for l in self.con.execute("PRAGMA table_info(playlist_items)")}
        self.assertEqual(colunas, {"playlist_id", "position", "video_key"})


class TestPastas(Pasta):
    def setUp(self):
        super().setUp()
        with contextlib.redirect_stdout(io.StringIO()):
            self.con = banco.abrir(self.p("sql", "biblioteca.sqlite3"))
        self.addCleanup(lambda: self.con.close())  # o teste pode reabrir o banco
        self.musica = self.p("songs1", "Queen", "Song [aaaaaaaaaaa].mp3")
        escrever(self.musica)
        banco.registrar_download(self.con, "youtube:aaaaaaaaaaa", "u", banco.CONCLUIDO, video_id="aaaaaaaaaaa",
                                 path=self.musica)
        banco.salvar_resolucao(self.con, "youtube:aaaaaaaaaaa", resultado("aaaaaaaaaaa", "Song", ["Queen"]), self.musica)
        banco.guardar_pasta(self.con, "musicas", self.p("songs1"))
        escrever(self.p("playlists", "Mix.m3u"), "#EXTM3U\n#EXTINF:200,Queen - Song\n../songs1/Queen/Song [aaaaaaaaaaa].mp3\n")
        banco.registrar_m3u(self.con, "Mix", self.p("playlists", "Mix.m3u"), "spotify", "SP1")
        self.con.commit()

    def test_reparo_quando_a_pasta_foi_renomeada_por_fora(self):
        os.rename(self.p("songs1"), self.p("songs"))
        relatorio = banco.reparar_caminhos(self.con, self.p("songs"), banco.pastas_m3u(self.con))
        self.assertEqual(relatorio["banco"], 1)
        self.assertEqual(banco.ler_faixa(self.con, "youtube:aaaaaaaaaaa")["audio_path"],
                         self.p("songs", "Queen", "Song [aaaaaaaaaaa].mp3"))
        with open(self.p("playlists", "Mix.m3u"), encoding="utf-8") as f:
            self.assertIn(os.path.join("..", "songs", "Queen", "Song [aaaaaaaaaaa].mp3"), f.read())

    def test_trava_quando_a_biblioteca_sumiu(self):
        for numero in range(3):
            caminho = self.p("songs1", "A", f"m{numero} [aaaaaaaaaa{numero}].mp3")
            escrever(caminho)
            banco.registrar_download(self.con, f"youtube:aaaaaaaaaa{numero}", "u", banco.CONCLUIDO, path=caminho)
        self.assertEqual(banco.biblioteca_sumiu(self.con, self.p("songs1")), "")
        os.rename(self.p("songs1"), self.p("outra"))
        self.assertIn("db move", banco.biblioteca_sumiu(self.con, self.p("songs1")))

    def test_db_move_renomeia_e_acerta_banco_m3u_e_pasta_guardada(self):
        from comandos import db

        saida = io.StringIO()
        with contextlib.redirect_stdout(saida):
            self.assertEqual(db.main(["move", "songs1", "songs"]), 0)  # simulação
        self.assertTrue(os.path.isdir(self.p("songs1")))
        self.con.close()
        with contextlib.redirect_stdout(saida):
            self.assertEqual(db.main(["move", "songs1", "songs", "-y"]), 0)
        with contextlib.redirect_stdout(io.StringIO()):
            self.con = banco.abrir(self.p("sql", "biblioteca.sqlite3"))
        self.assertFalse(os.path.exists(self.p("songs1")))
        novo = self.p("songs", "Queen", "Song [aaaaaaaaaaa].mp3")
        self.assertEqual(banco.ler_faixa(self.con, "youtube:aaaaaaaaaaa")["audio_path"], novo)
        self.assertEqual(banco.pasta_guardada(self.con, "musicas"), self.p("songs"))
        with open(self.p("playlists", "Mix.m3u"), encoding="utf-8") as f:
            self.assertEqual(f.read().splitlines()[2], os.path.join("..", "songs", "Queen", "Song [aaaaaaaaaaa].mp3"))

    def test_db_move_depois_de_renomear_por_fora(self):
        from comandos import db

        self.con.close()
        os.rename(self.p("songs1"), self.p("musicas"))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(db.main(["move", "songs1", "musicas", "-y"]), 0)
            self.con = banco.abrir(self.p("sql", "biblioteca.sqlite3"))
        self.assertTrue(os.path.isfile(banco.ler_faixa(self.con, "youtube:aaaaaaaaaaa")["audio_path"]))
        self.assertEqual(banco.pasta_guardada(self.con, "musicas"), self.p("musicas"))

    @unittest.skipIf(os.name == "nt", "atalhos (symlinks) no Windows exigem permissão especial")
    def test_db_move_de_pasta_de_artista_refaz_os_atalhos(self):
        from comandos import db

        os.makedirs(self.p("songs1", "Freddie"))
        os.symlink(os.path.join("..", "Queen", "Song [aaaaaaaaaaa].mp3"), self.p("songs1", "Freddie", "Song [aaaaaaaaaaa].mp3"))
        self.con.close()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(db.main(["move", os.path.join("songs1", "Queen"), os.path.join("songs1", "Queen II"), "-y"]), 0)
        self.assertTrue(os.path.isfile(self.p("songs1", "Freddie", "Song [aaaaaaaaaaa].mp3")))  # o atalho funciona


class TestCaminhos(Pasta):
    def test_banco_portavel_entre_sistemas(self):
        with contextlib.redirect_stdout(io.StringIO()):
            con = banco.abrir(self.p("sql", "biblioteca.sqlite3"))
        self.addCleanup(con.close)
        self.assertEqual(banco.relativo(con, self.p("songs", "A", "x.mp3")), "../songs/A/x.mp3")
        self.assertEqual(banco.absoluto(con, "../songs/A/x.mp3"), self.p("songs", "A", "x.mp3"))
        self.assertEqual(banco.absoluto(con, "..\\songs\\A\\x.mp3"), self.p("songs", "A", "x.mp3"))  # feito no Windows

    def test_traduzir_so_o_que_esta_dentro(self):
        self.assertEqual(banco.traduzir(self.p("songs1", "A", "x.mp3"), self.p("songs1"), self.p("songs")),
                         self.p("songs", "A", "x.mp3"))
        self.assertIsNone(banco.traduzir(self.p("songs10", "x.mp3"), self.p("songs1"), self.p("songs")))
        self.assertEqual(banco.traduzir(self.p("songs1"), self.p("songs1"), self.p("songs")), self.p("songs"))


class TestDadosNoMp3(Pasta):
    def test_dados_compactos_e_legiveis(self):
        r = resultado("aaaaaaaaaaa", "Song", ["Queen"])
        texto = banco.dados_para_mp3(r)
        dados = json.loads(texto)
        self.assertEqual(dados["formato"], 1)
        self.assertNotIn("thumbnails", dados["resultado"]["metadata"])
        self.assertLess(len(texto), len(json.dumps(r)) / 3)

    @unittest.skipUnless(TEM_MUTAGEN, "precisa do mutagen")
    def test_ida_e_volta_no_mp3(self):
        musica = self.p("songs", "Queen", "Song [aaaaaaaaaaa].mp3")
        escrever(musica)
        r = resultado("aaaaaaaaaaa", "Song", ["Queen"], album="Álbum")
        self.assertTrue(banco.gravar_dados_no_mp3(musica, r))
        self.assertFalse(banco.gravar_dados_no_mp3(musica, r))  # igual: não regrava
        lido, _ = banco.ler_tags_pltube(musica)
        self.assertEqual(lido, banco.compactar(r))


class SemInternet:
    """YouTube e YouTube Music falsos: o teste falha se o programa tentar usá-los."""

    def __enter__(self):
        import pltube

        def proibido(*_a, **_k):
            raise AssertionError("tentou usar a internet")

        self.originais = (pltube.extrair_metadados, pltube.baixar_musica)
        pltube.extrair_metadados = pltube.baixar_musica = proibido
        return self

    def __exit__(self, *_):
        import pltube

        pltube.extrair_metadados, pltube.baixar_musica = self.originais


class TestCriarDoZero(Pasta):
    def test_db_create_sem_internet(self):
        from comandos import db

        escrever(self.p("songs", "Queen", "Song A [aaaaaaaaaaa].mp3"))
        escrever(self.p("songs", "Muse", "Song B [bbbbbbbbbbb].mp3"))
        escrever(self.p("csvs", "Rock.csv"), csv_de("aaaaaaaaaaa", "ccccccccccc", "bbbbbbbbbbb"))
        escrever(self.p("csvs", "OTHER", "Rain.csv"), csv_de("bbbbbbbbbbb"))
        escrever(self.p("spotify.csv"), "playlist,playlist_id,snapshot_id\nX,1,2\n")
        with SemInternet(), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(db.main(["create", "-c", "csvs"]), 0)  # simulação
            self.assertFalse(os.path.exists(self.p("sql", "biblioteca.sqlite3")))
            self.assertEqual(db.main(["create", "-c", "csvs", "-y"]), 0)
        con = sqlite3.connect(self.p("sql", "biblioteca.sqlite3"))
        self.addCleanup(con.close)
        estados = dict(con.execute("SELECT video_id, download_status FROM music_tracks").fetchall())
        self.assertEqual(estados, {"aaaaaaaaaaa": "CONCLUIDO", "bbbbbbbbbbb": "CONCLUIDO", "ccccccccccc": "PENDENTE"})
        listas = dict(con.execute("SELECT name, complete FROM playlists").fetchall())
        self.assertEqual(listas, {"Rock": 0, "Rain": 1})  # Rock tem uma música para baixar
        self.assertEqual(con.execute("SELECT next_row FROM playlists WHERE name = 'Rock'").fetchone()[0], 1)
        self.assertEqual(con.execute("SELECT COUNT(*) FROM playlist_items").fetchone()[0], 3)
        self.assertEqual(con.execute("SELECT COUNT(*) FROM music_tracks WHERE result_json != ''").fetchone()[0], 2)

    def test_db_create_guarda_o_banco_anterior(self):
        from comandos import db

        escrever(self.p("songs", "Queen", "Song A [aaaaaaaaaaa].mp3"))
        with contextlib.redirect_stdout(io.StringIO()):
            banco.abrir(self.p("sql", "biblioteca.sqlite3")).close()
            with SemInternet():
                self.assertEqual(db.main(["create", "-y"]), 0)
        self.assertTrue(any(n.startswith("recriado-") for n in os.listdir(self.p("sql", "backup"))))


if __name__ == "__main__":
    unittest.main()
