# Svidious

昔の Invidious のような、**軽量な個人用 YouTube フロントエンド**です。

Invidious 本体は PostgreSQL や companion などの構成要素があり、
公式ドキュメントでもメモリ 2GB・ディスク 20GB 程度が推奨されています。
「自宅サーバーや小さな VPS で動かすには重すぎる」というのが出発点で、
Svidious は機能を思い切って絞ることで、**Python 標準ライブラリだけ**で
動く小さなアプリにしました。

> Svidious は非公式の個人プロジェクトです。YouTube / Google /
> Invidious プロジェクトとは関係ありません。

## なぜ軽いのか（Invidious との違い）

| | Invidious | Svidious |
|---|---|---|
| 実行環境 | Crystal 製バイナリ + PostgreSQL + companion 等 | Python 3.10+ 標準ライブラリのみ |
| データベース | PostgreSQL が必要 | **なし**（メモリ内キャッシュのみ） |
| アカウント | 独自アカウント登録・ログイン | **なし**（チャンネル登録は Cookie に保存） |
| 動画変換 | なし（プロキシ再生） | なし（プロキシ再生、変換しない） |
| JavaScript | プレイヤー等で使用 | **不要**（サーバー側で HTML 生成、`<video>` タグ再生） |
| 依存関係 | 複数サービス | **yt-dlp[default,deno] のみ**（外部コマンド。Docker 版は PO トークンプロバイダ同梱） |
| メモリ目安 | 推奨 2GB | 数十 MB 程度（yt-dlp 実行時を除く） |

割り切っていること:

- **高画質（1080p 以上）は基本的に非対応**です。YouTube の高画質は
  音声と映像が分離した DASH 形式で、再生には JS プレイヤーでの合成が
  必要になります。軽量さ優先のため、音声+映像一体型（プログレッシブ）
  形式だけを扱います。実質的には **720p / 360p** が中心です
  （`MAX_HEIGHT` で上限変更可）。
- コメント表示、プレイリスト、履歴、通知、字幕の合成などは未対応です。
- 検索・再生はすべて yt-dlp 経由です。YouTube の仕様変更で
  yt-dlp が壊れることがあるため、**yt-dlp を最新に保つ**ことが重要です。

## 機能

- 検索（yt-dlp の `ytsearch` 使用、結果はメモリ内 TTL キャッシュ）
- 動画再生（HTML5 `<video controls>`、画質切り替えリンク付き）
  - ストリームは Range ヘッダーを転送しながらチャンク単位で
    プロキシします（全体をメモリに読み込みません）
  - `PROXY_STREAM=0` でリダイレクト再生にもできます
- チャンネルページ（動画一覧、登録／登録解除ボタン）
- チャンネル登録（アカウント不要。チャンネル ID を Cookie
  `svidious_subs` に保存。SameSite=Lax）
- ホームの新着フィード（YouTube の RSS
  `https://www.youtube.com/feeds/videos.xml?channel_id=...` を
  標準ライブラリの XML パーサで取得。チャンネル単位の失敗は許容）
- サムネイルのプロキシ（動画 ID から `i.ytimg.com` の URL を生成。
  任意 URL の指定は不可。サーバー側キャッシュ付き。
  クラウド向けに `DIRECT_THUMBNAILS=1` で直接読み込みも可）
- ダーク／ライト表示（`prefers-color-scheme` 追従）、レスポンシブ、
  JavaScript 不要
- yt-dlp の同時実行数制限（弱いサーバーを潰さないため）、
  タイムアウト、件数上限付きキャッシュ
- 速度対策: 同じ検索・動画への同時リクエストを 1 回の yt-dlp
  実行にまとめる single-flight、成功した player_client の学習、
  ブロックされた client の一時スキップ、失敗の短時間キャッシュ
  （再読み込みで何分も待たされない）、RSS フィードの並列取得、
  HTML の gzip 圧縮
- PO トークン対応: Docker 版は bgutil PO トークンプロバイダを
  ループバック限定で同梱（Render / Railway 等のデータセンター IP
  対策）。外部プロバイダは `POT_PROVIDER_URL` で指定可
- セキュリティヘッダー、HTML エスケープ、開かれたプロキシに
  ならない設計（下記「セキュリティ」参照）
- `GET /healthz` ヘルスチェック

## 必要なもの

- Python 3.10 以上（アプリ本体は標準ライブラリのみ）
- [yt-dlp](https://github.com/yt-dlp/yt-dlp)（外部コマンドとして実行）

```sh
pip install -U "yt-dlp[default,deno]"
```

> **重要:** 素の `pip install yt-dlp` では足りません。現在の yt-dlp は
> YouTube の JS チャレンジ解決に `yt-dlp-ejs`（`[default]`）と
> JavaScript ランタイム（`[deno]`、または Node 22 以上）が必要です。
> これがないと「検索はできるのに再生形式だけ取れない」状態になります。
> Node を使う場合は Svidious が自動で `--js-runtimes node` を付けます
> （`YTDLP_JS_RUNTIME` で明示指定も可）。

## 使い方

```sh
git clone https://github.com/keikyu1000gata/Svidious.git
cd Svidious
pip install -U "yt-dlp[default,deno]"
python3 app.py
# ブラウザで http://127.0.0.1:8080/ を開く
```

LAN 内の他の端末から使いたい場合は `HOST=0.0.0.0` を付けます
（公開範囲の注意は「セキュリティ」を読んでください）。

```sh
HOST=0.0.0.0 PORT=8080 python3 app.py
```

## 環境変数

| 変数 | 既定値 | 説明 |
|---|---|---|
| `HOST` | `127.0.0.1`（Render/Railway では `0.0.0.0`） | バインドアドレス。LAN 公開は `0.0.0.0` |
| `PORT` | `8080` | ポート番号（Render/Railway の注入値を自動使用） |
| `MAX_HEIGHT` | `720` | 再生候補にするプログレッシブ形式の最大高さ |
| `CACHE_TTL` | `900` | 検索・チャンネル・RSS のキャッシュ秒数（0 で無効） |
| `WATCH_CACHE_TTL` | `1800` | 動画情報（署名 URL 含む）のキャッシュ秒数 |
| `NEGATIVE_CACHE_TTL` | `60` | 再生取得失敗を覚える秒数（`&refresh=1` で即再試行可） |
| `THUMBNAIL_CACHE_TTL` / `THUMBNAIL_CACHE_ENTRIES` | `86400` / `256` | サムネイルのサーバー側キャッシュ |
| `CACHE_MAX_ENTRIES` | `128` | キャッシュ最大件数 |
| `SEARCH_RESULTS` | `20` | 検索結果の最大件数 |
| `YTDLP_BIN` | `yt-dlp` | yt-dlp 実行ファイルのパス |
| `YTDLP_COOKIES` | （なし） | cookies.txt のパス（bot チェック対策。任意） |
| `YTDLP_EXTRA_ARGS` | （なし） | yt-dlp へそのまま渡す追加引数（後述） |
| `YTDLP_PLAYER_CLIENTS` | `android_vr,mweb,web_embedded,tv` | 再生取得で順に試す player_client（最後に default。`default` を書けばその位置で試行。空でも default のみ試行） |
| `YTDLP_TIMEOUT` | `20` | yt-dlp 1 回のタイムアウト秒数 |
| `YTDLP_WATCH_DEADLINE` | `45` | player_client フォールバック全体の上限秒数 |
| `YTDLP_SOCKET_TIMEOUT` | `8` | yt-dlp のソケットタイムアウト秒数 |
| `YTDLP_RETRIES` | `1` | yt-dlp のリトライ回数（失敗を早く切り上げるため少なめ） |
| `YTDLP_CLIENT_COOLDOWN` | `300` | bot ブロックされた client をスキップする秒数 |
| `YTDLP_JS_RUNTIME` | `auto` | `auto` / `deno` / `node` / `quickjs` / `bun` / `none` |
| `POT_PROVIDER_URL` | （なし。Docker 版は `http://127.0.0.1:4416`） | bgutil PO トークンプロバイダの URL |
| `MAX_CONCURRENT_YTDLP` | `2`（Render/Railway では `1`） | yt-dlp の同時実行上限 |
| `PROXY_STREAM` | `1` | `0` でプロキシせず googlevideo へリダイレクト |
| `EMBED_FALLBACK` | `1` | 再生取得がブロックされた／再生可能形式がない場合に公式の埋め込みプレーヤー（youtube-nocookie）へフォールバック。`0` で無効化（YouTube のプレーヤーを一切読み込まない） |
| `DIRECT_THUMBNAILS` | `0`（Render/Railway/Docker では `1`） | `1` でブラウザが `i.ytimg.com` から直接サムネイル取得（高速化。利用者 IP が Google に見える） |
| `COOKIE_SECURE` | `0`（Render/Railway では `1`） | HTTPS 背後で動かす場合に `1`（Cookie に Secure 付与） |
| `VERBOSE` | `0` | `1` でアクセスログと yt-dlp の stderr を表示 |

### bot チェック / PO トークンについて

YouTube は環境によって「Sign in to confirm you're not a bot」などの
bot チェックや、PO トークン（Proof of Origin token）を要求することが
あります。特にデータセンターの IP（Render / Railway 等）では
「検索は通るのに再生だけ失敗する」形で起きやすいです。対処の順番:

1. **yt-dlp[default,deno] が入っているか確認する**
   （`pip install -U "yt-dlp[default,deno]"`）。EJS / JS ランタイム
   不足は再生形式が取れない最大の原因です。
   Svidious は player_client を `android_vr → mweb → web_embedded →
   tv → default` の順に自動で試し、成功した client を次回から
   優先します。全体で `YTDLP_WATCH_DEADLINE`（既定 45 秒）を超えて
   待ち続けることはありません。
2. **PO トークンプロバイダを使う**。Docker 版（既定の `Dockerfile`）は
   [bgutil-ytdlp-pot-provider](https://github.com/Brainicism/bgutil-ytdlp-pot-provider)
   を同一コンテナ内でループバック限定（`127.0.0.1:4416`）で起動し、
   プラグインも同梱しています。別途プロバイダを立てている場合は
   `POT_PROVIDER_URL=http://127.0.0.1:4416` のように指定してください。
   ※ PO トークンで bot チェック回避が保証されるわけではありません。
   プロバイダは認証なしなので、**外部に公開しないでください**。
3. ブラウザからエクスポートした cookies.txt を
   `YTDLP_COOKIES=/path/to/cookies.txt` で渡す。
   ※ cookies はアカウントの認証情報そのものです。取り扱い注意。
   捨てアカウント推奨。リポジトリにコミットしないでください
   （`.gitignore` 済み）。チャット等に中身を貼るのも厳禁です。
4. その他の yt-dlp 引数は `YTDLP_EXTRA_ARGS` で渡せます。例:

   ```sh
   YTDLP_EXTRA_ARGS="--extractor-args youtube:player_client=mweb" python3 app.py
   ```

   `YTDLP_EXTRA_ARGS` はシェル形式で分割して yt-dlp にそのまま
   渡されます。自分で管理するサーバーでのみ設定してください。
5. それでも再生できない環境（Render 等のデータセンター IP）では、
   既定で有効な埋め込みフォールバックにより、再生取得に失敗したときだけ
   公式の埋め込みプレーヤー（youtube-nocookie）で再生します。
   埋め込みは視聴者のブラウザ側で動くためサーバーの IP の影響を
   受けませんが、YouTube のプレーヤー（JS）がブラウザに読み込まれ、
   埋め込み元のオリジンが YouTube に伝わります。投稿者が埋め込みを
   無効化した動画は再生できません。既定では無効です。

## systemd で常駐させる例

`/etc/systemd/system/svidious.service`:

```ini
[Unit]
Description=Svidious - lightweight YouTube frontend
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=svidious
WorkingDirectory=/opt/svidious
Environment=HOST=0.0.0.0
Environment=PORT=8080
# Environment=YTDLP_COOKIES=/opt/svidious/cookies.txt
ExecStart=/usr/bin/python3 /opt/svidious/app.py
Restart=on-failure
# 軽量アプリなので、メモリ上限を付けておくと安心です
MemoryMax=256M

[Install]
WantedBy=multi-user.target
```

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now svidious
```

yt-dlp の定期更新も cron / systemd timer で回すと安定します:

```sh
# 例: 毎日深夜に yt-dlp を更新
0 4 * * * /usr/bin/pip3 install -U "yt-dlp[default,deno]"
```

## Docker（任意）

`Dockerfile` は PO トークンプロバイダ同梱の all-in-one 版です
（Railway / Render の Docker デプロイ向け）。プロバイダは
`127.0.0.1:4416` のみにバインドされ、外部には公開されません。
無効化したい場合は `POT_PROVIDER=0` を渡してください。

```sh
docker build -t svidious .
docker run --rm -p 8080:8080 svidious
```

自宅サーバー等の住宅回線では、プロバイダなしの軽量版
`Dockerfile.lite` で十分なことが多いです。

```sh
docker build -f Dockerfile.lite -t svidious-lite .
docker run --rm -p 8080:8080 svidious-lite
```

yt-dlp を更新したいときはイメージを再ビルドしてください
（`docker build --no-cache`）。
なお同梱する bgutil-ytdlp-pot-provider は GPL-3.0 ライセンスです
（Svidious 本体は MIT）。

## Render にデプロイする場合

同梱の `render.yaml`（Blueprint）と `requirements.txt` で、
Render の Python 環境にそのままデプロイできます。Render が注入する
`PORT` を読み、`RENDER=true` のときは自動で `0.0.0.0` に
バインドします（`HOST` の設定は不要です）。サムネイル直接読み込みと
yt-dlp 同時実行 1 件も自動で有効になります。

**既存サービスの場合は、まず再デプロイ（Manual Deploy →
Deploy latest commit）だけ試してください。**
`requirements.txt` が `yt-dlp[default,deno]` になったことで、
再生取得に必要な EJS / Deno が入るようになりました。

それでも再生できない場合:

- **Docker サービスとして作り直す**と、PO トークンプロバイダ同梱の
  `Dockerfile` が使えます。Render は既存サービスの runtime や
  リージョンを後から変更できないため、新規作成が必要です。
  その際リージョンは **Singapore** が日本から最速です。
- cookies を使う場合は、Secret Files に `cookies.txt` を登録し
  （`/etc/secrets/cookies.txt` に配置）、環境変数
  `YTDLP_COOKIES=/etc/secrets/cookies.txt` を設定して再デプロイします。
  cookies は期限切れ・無効化されることがあります。

**遅さについて:** 無料プランは約 15 分アイドルでスリープし、
次のアクセスで起動に約 1 分かかります。CPU も約 0.1 コアと弱いため、
yt-dlp の実行自体が遅くなります。これは Render 側の仕様で、
コードでは解消できません。有料プランにするか、Railway / 自宅
サーバーへ移すのが確実です。

## Railway にデプロイする場合

リポジトリの `Dockerfile`（PO トークンプロバイダ同梱版）が
自動で使われます。Railway が注入する `PORT` を読み、自動で
`0.0.0.0` にバインドします。追加の環境変数は基本不要です。

- リージョンはダッシュボードで **Singapore
  （asia-southeast1-eqsg3a）** を選ぶと日本から速くなります。
- 更新時は再デプロイしてください（yt-dlp と EJS が最新化されます）。
- それでも bot チェックで弾かれる場合は、cookies.txt を
  ボリューム等に置いて `YTDLP_COOKIES` で渡すか、自宅サーバー等の
  住宅回線寄りの IP で動かすのが一番安定します
  （Tailscale や Cloudflare Tunnel 経由の公開も可）。

## セキュリティ / 公開範囲の注意

- **個人・LAN 利用を前提**にしています。認証機能はありません。
  インターネットに直接公開すると、誰でもあなたのサーバー経由で
  YouTube を視聴できる状態になり、帯域や IP 評判の面で問題に
  なり得ます。公開する場合はリバースプロキシ側で認証
  （Basic 認証など）と HTTPS を付けてください。その際は
  `COOKIE_SECURE=1` も設定してください。
- ストリームのプロキシ先は、**yt-dlp がその動画について返した URL
  のうち、googlevideo / youtube ドメインのものだけ**に制限して
  います。クライアントが任意の URL を指定して中継させることは
  できません（オープン・プロキシ / SSRF 対策）。動画 ID・
  チャンネル ID・形式 ID は形式を厳密に検証します。
- サムネイルも動画 ID から生成した URL のみ取得します。
  ただし `DIRECT_THUMBNAILS=1`（クラウド既定）ではブラウザが
  `i.ytimg.com` に直接接続するため、利用者の IP が Google に
  見えます。プライバシー重視なら `DIRECT_THUMBNAILS=0` に
  してください（その分サーバー経由で少し遅くなります）。
- PO トークンプロバイダは認証がありません。Docker 版では
  ループバック限定で起動しますが、自分で立てる場合も
  外部公開しないでください。
- 検索語やタイトル・概要欄など、外部由来の文字列はすべて
  HTML エスケープします。
- チャンネル登録は Cookie のみで、サーバー側に個人情報は
  保存しません。ただしプロキシ再生では、視聴リクエスト自体は
  サーバーの IP から YouTube へ出ていきます。
- `PROXY_STREAM=0`（リダイレクト再生）はサーバー帯域を節約
  できますが、ブラウザが直接 googlevideo に接続するため、
  利用者の IP が Google に見えます。プライバシー重視なら
  既定のプロキシ再生のままにしてください。

## 制限事項まとめ

- 画質はプログレッシブ形式のみ（実質 720p / 360p 中心）。
  1080p 以上の DASH 再生は非対応。
- ライブ配信は再生できない場合があります。
- 年齢制限・地域制限・メンバー限定などの動画は、cookies を
  設定しないと取得できません。
- YouTube / yt-dlp の仕様変更で突然動かなくなることがあります。
  まず yt-dlp の更新を試してください。
- 検索結果やフィードはキャッシュされるため、最大 15 分程度
  古い場合があります（`CACHE_TTL` で調整。URL に `&refresh=1` を
  付けると即時再取得）。

## テスト

標準ライブラリの unittest のみで、偽の yt-dlp を使って
ネットワークなしで実行できます。

```sh
python3 -m py_compile app.py
python3 -m unittest discover -s tests -v
```

## ファイル構成

```
app.py            本体（単一ファイル）
tests/test_app.py テスト（偽 yt-dlp 使用）
Dockerfile        PO トークンプロバイダ同梱 Docker イメージ
Dockerfile.lite   プロバイダなし軽量 Docker イメージ
entrypoint.sh     Docker 版の起動スクリプト
requirements.txt  Render 等向け依存関係（yt-dlp[default,deno] 等）
render.yaml       Render Blueprint
README.md         このファイル
LICENSE           MIT
```

## ライセンス

MIT License（`LICENSE` 参照）。
