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
| 実行環境 | Crystal 製バイナリ + PostgreSQL + companion 等 | Python 3.9+ 標準ライブラリのみ |
| データベース | PostgreSQL が必要 | **なし**（メモリ内キャッシュのみ） |
| アカウント | 独自アカウント登録・ログイン | **なし**（チャンネル登録は Cookie に保存） |
| 動画変換 | なし（プロキシ再生） | なし（プロキシ再生、変換しない） |
| JavaScript | プレイヤー等で使用 | **不要**（サーバー側で HTML 生成、`<video>` タグ再生） |
| 依存関係 | 複数サービス | **yt-dlp のみ**（外部コマンド） |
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
  任意 URL の指定は不可）
- ダーク／ライト表示（`prefers-color-scheme` 追従）、レスポンシブ、
  JavaScript 不要
- yt-dlp の同時実行数制限（弱いサーバーを潰さないため）、
  タイムアウト、件数上限付きキャッシュ
- セキュリティヘッダー、HTML エスケープ、開かれたプロキシに
  ならない設計（下記「セキュリティ」参照）
- `GET /healthz` ヘルスチェック

## 必要なもの

- Python 3.9 以上（追加パッケージ不要）
- [yt-dlp](https://github.com/yt-dlp/yt-dlp)（外部コマンドとして実行）

```sh
pip install -U yt-dlp   # 更新も同じコマンド。こまめにどうぞ
```

## 使い方

```sh
git clone https://github.com/keikyu1000gata/Svidious.git
cd Svidious
pip install -U yt-dlp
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
| `HOST` | `127.0.0.1` | バインドアドレス。LAN 公開は `0.0.0.0` |
| `PORT` | `8080` | ポート番号 |
| `MAX_HEIGHT` | `720` | 再生候補にするプログレッシブ形式の最大高さ |
| `CACHE_TTL` | `300` | 検索・動画情報・RSS のキャッシュ秒数（0 で無効） |
| `CACHE_MAX_ENTRIES` | `128` | キャッシュ最大件数 |
| `SEARCH_RESULTS` | `20` | 検索結果の最大件数 |
| `YTDLP_BIN` | `yt-dlp` | yt-dlp 実行ファイルのパス |
| `YTDLP_COOKIES` | （なし） | cookies.txt のパス（bot チェック対策。任意） |
| `YTDLP_EXTRA_ARGS` | （なし） | yt-dlp へそのまま渡す追加引数（後述） |
| `YTDLP_PLAYER_CLIENTS` | `tv,android_vr,web_embedded,ios` | 再生取得がブロックされた／再生可能形式がない場合に順に試す player_client（空で無効化） |
| `YTDLP_TIMEOUT` | `30` | yt-dlp 1 回のタイムアウト秒数 |
| `MAX_CONCURRENT_YTDLP` | `2` | yt-dlp の同時実行上限 |
| `PROXY_STREAM` | `1` | `0` でプロキシせず googlevideo へリダイレクト |
| `COOKIE_SECURE` | `0` | HTTPS 背後で動かす場合に `1`（Cookie に Secure 付与） |
| `VERBOSE` | `0` | `1` でアクセスログと yt-dlp の stderr を表示 |

### bot チェック / PO トークンについて

YouTube は環境によって「Sign in to confirm you're not a bot」などの
bot チェックや、PO トークン（Proof of Origin token）を要求することが
あります。特にデータセンターの IP では起きやすいです。対処の順番:

1. **yt-dlp を最新版に更新する**（`pip install -U yt-dlp`）。
   多くの場合はこれで直ります。
   なお Svidious は、検索が通っても再生取得だけ 403 になる環境
   （Render 等）向けに、player_client を自動で切り替えて
   再試行します（`YTDLP_PLAYER_CLIENTS`）。
2. ブラウザからエクスポートした cookies.txt を
   `YTDLP_COOKIES=/path/to/cookies.txt` で渡す。
   ※ cookies はアカウントの認証情報そのものです。取り扱い注意。
   リポジトリにコミットしないでください（`.gitignore` 済み）。
3. PO トークンプロバイダ（例: bgutil-ytdlp-pot-provider 等の
   yt-dlp プラグイン）を使う場合は、その引数を
   `YTDLP_EXTRA_ARGS` で渡せます。例:

   ```sh
   YTDLP_EXTRA_ARGS="--extractor-args youtube:player_client=web" python3 app.py
   ```

   `YTDLP_EXTRA_ARGS` はシェル形式で分割して yt-dlp にそのまま
   渡されます。自分で管理するサーバーでのみ設定してください。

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
0 4 * * * /usr/bin/pip3 install -U yt-dlp
```

## Docker（任意）

同梱の `Dockerfile` でイメージを作れます。ただし「軽さ」が売りなので、
まずは素の Python で動かすのがおすすめです。

```sh
docker build -t svidious .
docker run --rm -p 8080:8080 svidious
```

yt-dlp を更新したいときはイメージを再ビルドしてください
（`docker build --no-cache`）。

## Render にデプロイする場合

同梱の `render.yaml`（Blueprint）と `requirements.txt` で、
Render の Python 環境にそのままデプロイできます。Render が注入する
`PORT` を読み、`RENDER=true` のときは自動で `0.0.0.0` に
バインドします（`HOST` の設定は不要です）。

ただし注意: **Render はデータセンター IP のため、YouTube に
403 / bot チェックで弾かれる可能性が高い**です（検索・再生が
エラーになる）。その場合の対処:

1. ブラウザから cookies.txt をエクスポートする
   （yt-dlp 公式 Wiki の手順参照。捨てアカウント推奨）。
2. Render ダッシュボードの対象サービス → Environment →
   Secret Files に `cookies.txt` として登録する
   （`/etc/secrets/cookies.txt` に配置されます）。
3. 環境変数 `YTDLP_COOKIES=/etc/secrets/cookies.txt` を設定して
   再デプロイする。

cookies は期限切れ・無効化されることがあるため、定期的な
差し替えが必要になる場合があります。また無料プランは
アイドル時にスリープし、ファイルシステムも揮発します。

確実に動かしたい場合は、自宅サーバー等の住宅回線寄りの IP で
動かすのが一番安定します（Tailscale や Cloudflare Tunnel 経由の
公開も可）。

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
- 検索結果やフィードはキャッシュされるため、数分古い場合が
  あります（`CACHE_TTL` で調整）。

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
Dockerfile        任意の Docker イメージ
README.md         このファイル
LICENSE           MIT
```

## ライセンス

MIT License（`LICENSE` 参照）。
