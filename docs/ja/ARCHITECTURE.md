<!-- source: docs/en/ARCHITECTURE.md blob 6aecf2c3dcc48543abab04fa730802a44a4c716f -->
[English](../en/ARCHITECTURE.md) | 日本語 · [目次に戻る](README.md)

> この文書は[英語版](../en/ARCHITECTURE.md)の翻訳。内容が異なる場合は英語版が優先する。

# アーキテクチャ

lyrics-video-app の作りをまとめる。層の分け方、曲ファイルがフレームになるまでの流れ、どの変更でも守る決まり、時間のかかる箇所、
新しい機能の置き場所を扱う。コードを変える人向け。使い方は[ユーザーガイド](USER_GUIDE.md)、セットアップとテストは[開発](DEVELOPMENT.md)を見る。

## 1. 層

アプリは 4 つの層でできている。各層は自分より下の層だけを使い、audio-spectrum-app には公開 API（`audio_spectrum`）だけを通して触れる。

```mermaid
flowchart TB
  subgraph commands["コマンドとページ"]
    cli["cli.py：start、sync、still、render、install-app"]
    web["web/：サーバーと sync ページ"]
  end
  subgraph frames["フレーム"]
    still["still.py、render.py、soundtrack.py"]
    backdrop["backdrop.py：LyricsBackdrop"]
    layers["layers.py：一度だけ描く絵"]
  end
  subgraph inputs["曲とデザイン"]
    config["config.py：曲ファイル"]
    design["design.py と designs/*.toml"]
    text["lyrics.py、timing.py"]
  end
  spectrum["audio-spectrum-app：Preview、render_stills、render_video"]
  commands --> frames
  commands --> inputs
  frames --> inputs
  frames --> spectrum
```

| 層 | モジュール | 役割 |
|---|---|---|
| 曲とデザイン | `config.py`、`design.py`、`designs/*.toml`、`lyrics.py`、`timing.py`、`errors.py` | 曲ファイル、上書きを反映したデザイン、歌詞ファイル、タイミングファイル（LRC）を読んで検証する。パスは曲ファイルを基準に解決する |
| フレーム | `layers.py`、`backdrop.py`、`still.py`、`render.py`、`soundtrack.py` | フレームの部品（背景、曲名、字幕、クレジット）を描き、時刻に合わせてスペクトラムの下に重ね、静止画や動画のために audio-spectrum-app へ渡し、動画には曲の音声をそのまま入れる |
| audio-spectrum-app | `audio_spectrum`（別リポジトリ） | 曲をデコードして解析し、このアプリの backdrop の上にスペクトラムを描く。静止画にも動画にも使う |
| コマンドとページ | `cli.py`、`web/`、`app_files.py`、`app_bundle.py`、`app_icon.py` | 利用者の操作を下の層の呼び出しに変え、ファイルを書く。アプリ自身のファイルとアプリのバンドルも扱う |

フレームの層の補助のうち 2 つは、バージョン 0.2.0 で削除した旧ワークフローの字幕画像に由来する。
`caption_image.py` は `classic` の字幕帯を旧スクリプトの決まりで描き、`contact_sheet.py` は `still` の比較画像を作る。`fonts.py` は両方のためにフォントファイルを開く。

## 2. 曲ファイルから静止画まで

静止画は、ある時刻の動画のフレームそのもの。`still` も sync ページも同じ手順で作る。

```mermaid
sequenceDiagram
  participant C as still か sync
  participant S as config、timing
  participant B as LyricsBackdrop
  participant P as audio-spectrum-app の Preview
  C->>S: 曲ファイル、デザイン、タイミングを読む
  S-->>C: Song、TimedLine の一覧
  C->>P: 曲をデコードする
  C->>B: 時刻付きの字幕、曲の長さ
  C->>B: prepare(width, height)
  C->>P: frames(preset, times, backdrop)
  P->>B: frame(index, index / fps)
  B-->>P: スペクトラムの下の RGB 画像
  P-->>C: スペクトラムを重ねたフレーム
```

1. `config.load_song` が曲ファイルを読み、デザインを決める。デザインは組み込みの名前、ユーザーフォルダの名前付きデザイン、またはファイルで、曲ファイルの `[design]` の上書きをその上に重ねる。
   `config.spectrum_preset` は曲ファイルとデザインからスペクトラムのプリセットを組み立てる。`still`、`render`、プレビュー、ページのすべてがこれを使い、
   `load_song` も一度呼ぶので、プリセットのキーが間違っていればすぐに失敗する。
2. `timing.read_lrc` がタイミングファイルを読み、`backdrop.timed_captions` がその行を `TimedCaption` に変える。
   字幕は、歌の途切れ、次の字幕の開始、曲の終わりのいずれかで終わる。
3. `LyricsBackdrop` はデザイン、字幕、曲の長さを受け取る。`prepare` は変わらない部分をすべて先に描くので、ファイルやフォントが
   見つからなければフレームを描く前に失敗する。
4. audio-spectrum-app がフレームごとに `backdrop.frame(index, seconds, width, height)` を呼び、返った画像の上にスペクトラムを描く。

### 動画全体

`render` は同じ backdrop を作り、audio-spectrum-app の `render_video` に渡す（`render.py`）。

1. `prepare_render` は、すぐ失敗しうる処理をこのプロセスで済ませる。曲ファイルとタイミングを読み、既存の出力を断り、曲を一度デコードして長さを求め、
   時刻を確かめ、`prepare` を呼ぶ。そのため画像やフォントが見つからなければ、ワーカーを起動する前に失敗する。返り値は `RenderJob` と概要だ。
2. `render` がそのジョブで `render_video` を呼ぶ。audio-spectrum-app は backdrop を pickle してワーカープロセスに送り、
   曲全体のフレームごとに（一部だけのときも `start` から）そこで `frame` を呼び、上にスペクトラムを描き、
   出力の隣の隠し一時ファイル（`frames_path`）に音声なしで書く。
3. `add_soundtrack`（`soundtrack.py`）が、ffmpeg で曲の音声ファイルを最終的な `.mov` に入れる。音声ストリームはそのままコピーする。
   `.mov` に入らないコーデックのときと曲の一部のとき（そのフレームに当たるサンプル、`VideoPart`）は、PCM として入れる。
   そのあと出力の音声と音声ファイルを 64 ビット浮動小数点にデコードし、MD5 を比べる。一致しなければ書き出しは失敗する。
   出力は一時的な名前で書いてから名前を変え、フレームのファイルはどの場合も消す。

そのため静止画は、対応する動画のフレームと（H.264 の圧縮を除けば）同じ画像になり、動画の音声は音声ファイルと同じサンプルを持つ。
Ctrl+C は `render_video` か ffmpeg の処理を中断し、それぞれが一時ファイルを消す。

### 時刻に合わせた字幕

デザインの `lead_seconds`、`fade_seconds`、`transition` が、歌う時刻を字幕ごとの表示区間に変える（`caption_windows`）。

- 字幕は歌う `lead` 秒前から現れ始め、`fade` 秒かけて濃くなる。
- 続けて歌う字幕の間では、`crossfade` なら古い字幕が消えていくのと同時に新しい字幕が現れる。`sequential` なら古い字幕は新しい字幕が現れ始める前に消えきる。
- 歌が途切れるところでは、終わりの時刻から消え始める。最後の字幕は曲の終わりで消えきる。
- 表示区間は 2 つ先の字幕の開始を越えないので、同時に重ねる字幕は 2 つまで。

sync ページは再生中の簡易表示のために、同じ区間を JavaScript で計算する。静止画とプレビュー動画はサーバーが `LyricsBackdrop` で描く。

### sync ページ

```mermaid
flowchart LR
  page["ブラウザのページ"]
  server["127.0.0.1 の web/app.py"]
  files["lyrics.txt、lyrics.lrc、song.toml、曲"]
  page -->|"GET /api/songs、POST /api/songs/open、POST /api/quit"| server
  page -->|"GET /api/song"| server
  page -->|"GET /api/audio（範囲指定）"| server
  page -->|"POST /api/still"| server
  page -->|"POST /api/timing、POST /api/design（保存）"| server
  page -->|"GET /api/fonts"| server
  page -->|"POST /api/preview、GET /api/preview/video"| server
  page -->|"POST /api/render、GET /api/render"| server
  server --> files
  server --> temp["一時フォルダの preview.mp4"]
  page -->|"POST /api/design/save-as"| server
  server --> designs["名前付きデザインのフォルダ"]
```

- `Songs` は開いている曲の `SyncSession` を持つか、何も持たない。何も持たないとき `/api/song` は 404 `no_song` を返し、ページは開始ページを出す
  （最近の曲は `app_files` から。「曲を開く…」は `web/dialogs.py` が `osascript` で macOS の `choose file` を実行する）。ほかの曲を開くときは、
  先に新しい曲を読み込んでから古いセッションを閉じる。書き出し中は断る。API へのリクエストのたびに時刻を `Songs.last_request` に記録する。
- 新しい曲と曲の設定モードは `config` を通して曲ファイルを書く。`create_song` は歌詞を読んで確かめてから、選んだファイルを今の場所のまま
  指す新しい曲ファイルを書く（`path_in_song_file`）。`write_song_settings` は曲名、クレジット、ファイル、既定のフォントを `tomlkit` で変え、
  ほかの部分は残す。どちらも書く前に新しい内容を読み込んで確かめる。`Songs.open` はファイルが見つからない曲を断り（`config.missing_files`、
  一覧付きの 409 `missing_files`）、ページは選び直させる（`/api/songs/repair`）。ページのダイアログはすべて、種類（`dialogs.KINDS`：曲、音声、
  画像、歌詞、フォント、フォルダ）を指定する `/api/choose` を通る。ダイアログは一度に一つだけ開き（ほかは 409 `dialog_open`）、閉じるまで
  ページは覆われる。
- `lyrics-video install-app`（`app_bundle.py`）は `Lyrics Video.app` を書く。中身は `Info.plist` とシェルスクリプトで、スクリプトは `PATH` に
  `uv` と `ffmpeg` のフォルダを加え（Finder から起動したアプリの `PATH` は短い）、`uv run --project <リポジトリ> lyrics-video start` をバックグラウンドで
  実行してすぐ終わる。そのためクリックのたびにスクリプトが動き、`start` が動いているアプリのページを開く。パスはインストール時に調べて書くので、
  バンドルは Mac ごとに作り、コミットしない。アイコン `Contents/Resources/AppIcon.icns` は、`app_icon.py` が Pillow で描くか
  （図形とページの色だけを使い、リポジトリに画像ファイルを置かない）、オーナーの画像（`--icon`）から作り、macOS の `iconutil` で `.icns` にする。
  `iconutil` がなければバンドルは標準のアイコンのままで、コマンドが警告を出す。
- `lyrics-video start` は曲なしのアプリモードでサーバーを動かす。ポートとトークンをアプリのフォルダの `server.json` に記録し（`app_files`。
  一時ファイル経由で書くので、オーナーだけが読める）、2 回目の `start` はそのサーバーが `/api/ping` に答えればそのページを開く。アプリモードでは、
  10 分間リクエストがなく書き出しもなければサーバーは自分で止まる。ページは開いている間 30 秒ごとに `/api/ping` を送る。「終了」（`/api/quit`）は
  セッションを閉じ（書き出しは求められたときだけ中止する）、応答を返してからサーバーを止める。
- `SyncSession` は曲を一度だけデコードし、`Preview` と `LyricsBackdrop` を 1 つずつ持つ。静止画を描く前に backdrop の字幕を差し替える
  （`set_captions`）。描き終えた絵はそのまま使い回す。
- デザインモードは、曲ファイルのデザインの上書きをページの中で編集する。静止画とプレビューのたびに、元にするデザインの名前と一緒に送る。
  サーバーは曲ファイルと同じ規則（`song_design`）で検証し、結果を `LyricsBackdrop.set_design` に渡す。描き直すが、背景の設定が変わらなければ
  縮小済みの背景画像はそのまま使う。`/api/song` は元にできる各デザインの値に加え、スペクトラムの元にできる各プリセットの値（`config.preset_values`）と、
  曲ファイル自身の `[spectrum]` の指定も送る。そのためページは変えた設定を示せる。`/api/fonts` は macOS の
  フォントフォルダと、曲ファイルのフォントがあるフォルダの書体を一覧にする（`fonts.font_faces`）。一覧はセッションごとに一度だけ作る。
- 「デザインとして保存」（`POST /api/design/save-as`）は、ページのデザイン（保存前でもよい）を名前付きデザインとしてユーザーフォルダ
  （`design.user_design_folder`、テストでは `$LYRICS_VIDEO_DESIGN_DIR`）に書く（`config.save_user_design`）。既定値と違うキーだけを書き、
  フォントとプリセットのファイルは絶対パスにするので、どの曲のフォルダからでも使える。`design.load_design` は名前を、組み込みのデザイン、
  名前付きデザイン、ファイルの順に探す。
- ページは `/api/audio` から範囲リクエストで曲を再生し、キーを押した時点の audio 要素の時刻を記録する。波形用に同じ音声をブラウザでもデコードする。
- 編集はすべてページのメモリに置く。書き込むのは保存のときだけで、タイミングファイルと、デザインを変えたときは曲ファイル
  （`config.write_design`）に書く。`[design]` テーブルを `tomlkit` で差し替えるので、ファイルのほかの部分とコメントは残る。
  書く前に新しい内容を読み込んで確かめるため、読み込めないデザインでは何も変わらない。
- 「プレビュー動画」は同じ `RenderTask` を `prepare_preview`（`render.py`）で始める。ページ上の今の行とデザイン（保存前でもよい）から、
  最大 960 × 540、15 fps、音声なしで作る（`preview_size`）。backdrop もスペクトラムもフレームの高さに合わせて縮むので、
  動画と同じデザイン・字幕・スペクトラムが映る。出力はセッションの一時フォルダで、前のプレビューは完成したときに置き換える。
  `GET /api/preview/video` が配信し、トークンは音声と同じく URL でも受け付ける。ページは音を消して再生し、唯一の時計である
  `<audio>` 要素との差を 0.1 秒以内に保つ。プレビュー作成後に変えた行には印を付ける。サーバーを止めると `SyncSession.close` がフォルダを消す。
- 「動画を書き出す」はまずダイアログを開き、`GET /api/render/options` の内容を表示する。内容は 2 つの形式（`h264`、`prores`）、
  それぞれのファイル名、ProRes の容量の見積もり（`prores_bytes`）、前回選んだ形式（アプリの `settings.json` の `render_codec`）だ。
  選んだ `codec` を付けた `POST /api/render` は、その形式を覚えてからセッションの `RenderTask` を始める。
  `prepare_render` はリクエストの中で動くので、エラーはすぐに返る。そのあと `render` がバックグラウンドのスレッドで動き、
  `cancel` はページのキャンセルにつながる。ページはタスクの状態を定期的に問い合わせる。状態の `step` は `frames`、次に `audio` になる。
  書き出すのは保存済みのタイミングファイルだけ。書き出しは動画とプレビューを合わせて一度に 1 つで、動画の書き出し中は保存を断る。サーバーを止めると書き出しをキャンセルし、終わるまで待つ。

## 3. どの変更でも守る決まり

- **フレーム `n` は時刻 `n / fps` の音声を映す。** 字幕とクレジットは時刻で置き、実時間の再生には頼らない。
- **動画の音声は、曲の音声ファイルとサンプル単位で同じ。** 劣化する形式に変換し直すことはなく、書き出しのたびに、
  動画に最終的な名前を付ける前に確かめる（`soundtrack.py`）。
- **backdrop は pickle でき、副作用がない。** 持つのは設定とパスだけで、絵は各プロセスで必要になったときに作る（`__getstate__` が捨てる）。
  `frame` の結果は引数だけで決まり、キャッシュした絵を書き換えない。
- **静止画は動画のフレームと一致する。** プレビューはすべて `LyricsBackdrop` と audio-spectrum-app の `Preview` を通し、別の描画経路を作らない。
  テストで確かめている（`test_a_still_is_the_backdrop_with_the_spectrum_drawn_over_it`、`test_stills_are_the_frames_of_the_video`）。
- **明示的なコマンドか保存なしには何も書かない。** コマンドはすべての画像を描き終えてから書き、`--overwrite` なしには上書きせず、
  各ファイルを一時ファイルと名前の変更で書く。ページが書くのは保存のとき（前のタイミングファイルと曲ファイルを `.bak` として残す）と「動画を書き出す」のときだけで、
  既存の動画を置き換える前には確認する。例外はプレビュー動画で、曲の横ではなくセッションの一時フォルダに書き、サーバーを止めると消す。
- **ほかの Web ページからページを操作させない。** サーバーは `127.0.0.1` で待ち受け、想定外の `Host` ヘッダーとセッショントークンのない
  API リクエストを拒む（URL のトークンは音声とプレビュー動画だけで有効）。クロスオリジン用のヘッダーは送らない。
- **audio-spectrum-app は公開 API だけを使う。** あちらに必要な変更は、あちらのリポジトリで計画する。
- **利用者向けのエラー**は `LyricsVideoError` のサブクラスで、ファイル名と、テキストファイルなら行番号を示す。

## 4. 性能

backdrop は audio-spectrum-app のワーカーで、スペクトラム（1080p で 1 フレーム約 20 ms）と並んでフレームごとに 1 回動く。軽く保つしくみは次のとおり
（[ADR-004](../working/DECISIONS.md#adr-004-text-for-video-frames-drawn-with-pillow-composed-in-numpy-in-the-render-workers)、英語のみ）。

- Pillow は文字の層をプロセスとフレームサイズごとに一度だけ、ストレートアルファの RGBA として描く。背景と曲名は一度だけ重ね、完全に表示した
  クレジットも同じく一度だけ重ねる。
- フレームごとには、キャッシュした画像を NumPy でコピーし、その時点の字幕と、フェード中のクレジットだけを重ねる。
- 各プロセスは直近 3 つの字幕を、すぐ重ねられる 16 ビット配列で持つ（`WIDE_CAPTIONS`）。ワーカーは連続したフレームを描くので、
  変換は字幕が現れるたびに 1 回で済み、曲が長くてもメモリは増えない。

`tools/time_backdrop.py` による M1、1080p での計測（Phase 2）では、既定の `soft` デザインで字幕ありが約 8 ms、クロスフェード中が約 17 ms。
スペクトラム付きで 279 秒の動画全体を書き出すと、どの組み込みデザインでも 143〜154 秒（曲の長さの 51〜55 %）かかる。
そのプレビュー動画（960 × 540、15 fps）は約 19 秒（7 %）でできる。
全体の表は各フェーズの受け入れ報告にある。

## 5. 新しい機能の置き場所

| 機能 | 置き場所 | 補足 |
|---|---|---|
| 新しい字幕の見た目 | `design.py` の `CaptionStyle.style` と、`layers.py` の `_<style>_caption` 関数 | `Layer` を 1 つ返せば、backdrop がほかと同じくキャッシュして重ねる |
| 別の揃え方 | `CaptionStyle.align` | 設定はすでにあるので、曲ファイルを変えずに済む |
| 新しいデザイン | `src/lyrics_video/designs/` の TOML ファイル | 組み込みデザインはファイル名で見つける |
| フレームの新しい部品 | `design.py` のスタイル、`layers.py` の層、`LyricsBackdrop` での重ね方 | 変わらないものは `_prepared_for` で一度だけ描き、変わる間だけフレームごとに重ねる |
| 別のタイミングの出どころ（MusicXML、自動合わせ） | `TimedLine` の一覧を返す読み込み関数 | `timing.py` が LRC として書く。backdrop は変えなくてよい |
| デザインモードの新しい設定 | `app.js` の `DESIGN_FIELDS` と、すべての `web/static/i18n/<code>.json` のラベル | キーは `design.py` にあること。ページはそれを上書きとして編集する |
| ページの新しい言語 | `web/static/i18n/<code>.json` と `app.js` の `LANGUAGES` | すべてのメッセージファイルがそろっているかをテストで確かめる |
