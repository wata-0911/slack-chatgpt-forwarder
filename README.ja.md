# slack-chatgpt-forwarder

[English](README.md) | 日本語

Slackチャンネルに投稿された完了報告を、**その作業を起動した既存のChatGPT
会話そのもの**へ転送します。確実に届けるか、届けずに保留するか。その
どちらかです。

## 課題

長く使い続けるChatGPTの「開発チャット」には、プロジェクトの文脈が蓄積
します。意思決定、制約、試したこと。そこからバックグラウンド作業
（別のエージェント、CIジョブ、スクリプト）を起動します。作業が終わったら、
完了報告は**同じ会話に**戻る必要があります。文脈があるのはそこだからです。

OpenAI APIではこれができません。APIは別の会話を始めてしまいます。報告を
手でコピペする方法は、ある時点までは機能しますが、複数の作業が並行して
走ったり、チャットが長さの上限に達して差し替わったり、不在時に報告が
届いたりすると破綻します。

このツールは、起動記録と完了報告が投稿されるSlackチャンネルを監視し、
各報告を作業を起動した起動記録と照合して、Playwrightで自分のログイン済み
Chromeを操作することで、起動元のChatGPTチャットへ届けます。

## 仕組み

```
development chat ──launches work──▶ background work
        │                                │
        │ posts launch record            │ posts completion report
        ▼                                ▼
              Slack channel (#work-reports)
                        │
                        ▼
              watch_slack.py (polls, matches, holds if unsure)
                        │
                        ▼
              send_to_chatgpt.py (Playwright, dedicated Chrome profile)
                        │
                        ▼
              the originating ChatGPT conversation
```

**起動記録**（作業開始時に投稿）:

```text
起動キー: ACME-B-INT121-SOME-TASK-20260101
宛先: dev-chat-b
レーン: B
```

英語ラベル（`Launch key:` / `Destination:` / `Lane:`）も使えます。
どちらのラベル集合も設定で変更できます。

**完了報告**（作業終了時に投稿）— 5項目:

```text
起動キー: ACME-B-INT121-SOME-TASK-20260101
最終結果: B121 done, all checks pass
PR名: example-pr
ZIP名: WORK-ACME-B-INT121-SOME-TASK.zip
Drive個別URL: https://example.com/artifact/1
SHA256: <64 hex chars>
```

既定では、watcherは**起動キー＋報告へのSlackパーマリンク**だけを転送します
（宛先チャットの文脈を小さく保つためです。ChatGPTがSlack連携でリンク先の
Slackメッセージを読めることが前提になります）。パーマリンクが取得できない
場合、または `"forward_format": "full"` を設定した場合は、代わりに
5項目＋起動キーを転送します。

## 信頼性の設計

核となる姿勢は、**振り分けが曖昧なときは、推測で送らずに報告を保留する**
ことです。保留された報告はログで確認でき、再処理できます。間違った
チャットへ送られた報告や、二重に送られた報告は、取り消すのがはるかに
困難です。長く使い続ける開発チャットでは、誤った報告が文脈を汚染します。

具体的には次の通りです。

- **振り分けは起動記録に従い、報告文からの推測では決めません。**
  PR番号やレーンだけでは宛先は決まりません。複数の作業が1つのPRを
  共有することがあるためです。
- **照合は厳密で、順序があります。** まず起動キーとZIP名の完全一致
  （`ZIP = WORK- + 起動キー + .zip`、正式なファイル名欄からだけ取得）、
  次にコア包含（接頭辞が違っても、キーのコア部分がZIP名の中にそのまま
  含まれている場合）、最後に設定されたレーンに対するINT番号照合
  （`B-INT121` ≡ `BINT121`、`-R<n>` の再起動サフィックスは別のトークン
  として扱います）。完全一致のみに設定されたレーンは、フォールバック
  経路には決して入りません。
- **一意性の判定には消費済み記録も含みます。** 起動記録の候補が2つあれば
  `AMBIGUOUS` で保留。すでに消費済みの記録に一致すれば `CONSUMED` で
  保留。レーンと宛先の矛盾や、複数レーンの識別子が混在する場合も
  保留します。
- **宛先の解決は完全一致のみです。** 登録済みの名前／エイリアス、完全な
  URL、または完全な会話IDだけを受け付けます。IDの断片や未登録の名前は
  保留します。
- **送信結果が不明な場合、自動再試行はしません。** 送信前に
  `send_intent` を永続化します。送信がタイムアウトしたり、クラッシュ
  したり、拒否されたりした場合は、報告は本人確認待ちとして保留されます。
  メッセージIDと起動キーの両方で保留するので、再投稿がすり抜けることも
  ありません。自動で再送されることは決してありません。送信途中の
  クラッシュは、再起動時に「結果不明」として復旧されます。状態を保存
  できない場合は、重複の危険を冒すよりwatcher自体が停止します。
- **送信側の誤送信ガード。** 宛先の会話が読み込めないと、ChatGPTは
  新規チャット画面に落ちることがあり、そこでは送信が「成功」して
  間違った会話に入ってしまいます。送信側は、入力前と送信直前の両方で、
  チャットIDがURLに残っていることと会話履歴が表示されていることを
  確認します。確認できなければ、送信せずに中止します。宛先は履歴のある
  既存チャットが前提なので、履歴が最後まで表示されないチャット
  （空の新規チャットを含む）は「開けていない」として扱います。
- **送信の受理は到達ではありません。** watcherは「送信済み」を記録
  します。到達は、宛先に期待通りの内容が表示されて初めて確認できます。
- **初回実行では履歴を再送しません。** 読み取り位置は最新メッセージまで
  進みます。dry-runでは何も進みません。
- **保留した報告は再処理できます。** `--retry-held` を使うと、起動記録が
  報告より後に届いた場合などに再照合できます。送信結果不明の保留には
  決して触れません（本人確認が必要です）。送信済み・消費済みの報告を
  再送することもなく、まだ照合できない報告は再び保留になります。
- **入力前の中止は「結果不明」になりません。** 送信側は、何も入力する前に
  中止した場合（誤送信ガード、入力欄が見つからない、ログイン切れ、
  ページ／ブラウザ起動失敗）に終了コード4で終わります。確実に送信して
  いないので、watcherは通常の保留として記録し、`--retry-held` で再処理
  できます。終了コード0は送信済み、それ以外の失敗（タイムアウトや入力
  開始後の失敗を含む）は結果不明として本人確認待ちになります。
- **ページング:** 各ポーリングでは、読み取り位置より新しい投稿を
  カーソルページングで全件取得します（200件×最大20ページ）。スリープや
  停止中に固定ウィンドウを超えても、報告を黙って落としません。上限に
  達した場合は、欠けた区間を飛ばさないよう読み取り位置を進めず、
  警告をログに残します。

## セットアップ

要件: Python 3.10+、Chrome、アプリをインストールできるSlackワークスペース。
macOSで開発・運用しています（launchd常駐）。watcherと送信側自体は
素のPython＋Playwrightです。

```bash
git clone <this-repo>
cd slack-chatgpt-forwarder
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/playwright install chromium   # if not using installed Chrome
```

### 1. Slackアプリ

<https://api.slack.com/apps> でアプリを作成し、botスコープ
`channels:history` と `channels:read`（プライベートチャンネルの場合は
`groups:history` / `groups:read` も）を追加して、ワークスペースに
インストールし、botを報告チャンネルに招待して、Bot User OAuth Token
（`xoxb-...`）をコピーします。

```bash
export SLACK_BOT_TOKEN="xoxb-..."
```

トークンを絶対にコミットしないでください。launchdセットアップでは
`~/.config/slack-chatgpt-forwarder/env`（権限600）に保存されます。

### 2. 設定

```bash
cp watch_config.example.json watch_config.json
```

`watch_config.json` を編集します。`channel` と `routes`（宛先名、
ChatGPTチャットのURL、レーン、エイリアス）を設定してください。この
ファイルにはチャットのURLが含まれます。gitignore対象になっています。
その状態を維持してください。

### 3. ChatGPTへのログイン（専用プロファイル）

```bash
.venv/bin/python send_to_chatgpt.py --login-only
```

開いたブラウザウィンドウでログインし（パスキー／Touch IDも使えます）、
Ctrl+Cで終了します。セッションは `./chrome-profile/` に保存されます。
これは生きたログインセッションです。絶対にコミットしたり共有したり
しないでください。専用プロファイルなので、普段使いのChromeを開いた
ままでも送信できます。

### 4. 試す

```bash
.venv/bin/python watch_slack.py --once --dry-run   # show, don't send
.venv/bin/python watch_slack.py --once             # run for real
```

### 5. daemonとして常駐させる（macOS）

```bash
export SLACK_BOT_TOKEN="xoxb-..."
bash setup_launchd.sh
tail -f ~/Library/Logs/slack-chatgpt-forwarder.log
```

daemonは60秒ごとにポーリングし、ログイン時に起動し、失敗時に再起動
します。Slackアプリを開いたままにする必要はありません。Macがスリープ
するとポーリングは一時停止し、報告を失うことなく再開します。ただし
送信中（約1分間）のスリープは避けてください。本人確認が必要な
「結果不明」の保留が発生します。

`"offscreen": true`（サンプルの既定値）では、送信ウィンドウは画面外に
開いてすぐに最小化されるので、作業の邪魔になりません。一瞬の表示は
あります。ヘッドレスモード（`"headless": true`）も存在しますが、
Cloudflareのbotチェックでブロックされることが一般的です。実用的な
代替はoffscreenです。

### 宛先の切り替え

ChatGPTの会話は長さの上限に達します。レーンを新しいチャットへ移すとき:

```bash
python switch_destination.py --from dev-chat-b --to dev-chat-b2 \
    --url https://chatgpt.com/c/<new-conversation-id>
launchctl kickstart -k gui/$(id -u)/com.slack-chatgpt-forwarder
```

旧名は既定でエイリアスとして残るので、すでにその名前で投稿された
起動記録も届きます。`no_alias_lanes` に含まれるレーンではエイリアスは
破棄され、旧名の記録は保留になります。切り替え前に宛先が中間の
チャットを経由して進んだ場合は、各中間名を順番に切り替えてください。
同じURLへの切り替えは拒否されます（コピペミス防止）。切り替え前に
タイムスタンプ付きの設定バックアップが書かれます。再起動前に、設定が
実際に変わったことを確認してください（`grep '"name"' watch_config.json`）。
口頭の「完了」は証拠になりませんし、送信中の再起動は「結果不明」の
保留を生みます。

### 保留した報告の再処理

起動記録が後から届いた（あるいは宛先を後から登録した）ために保留された
報告は、daemonを止めて次を実行してください。

```bash
launchctl bootout gui/$(id -u)/com.slack-chatgpt-forwarder
python watch_slack.py --retry-held
bash setup_launchd.sh   # daemonを再起動（トークンをexportした状態で）
```

`--retry-held` はまず新しい起動記録を登録し、それから通常の保留を
古い順に再処理します。送信結果不明の保留はこの方法では再試行されません。
先に宛先で到達を自分で確認してください。

## 設定リファレンス

| キー | 既定値 | 意味 |
|---|---|---|
| `channel` | — | 監視するチャンネル。`#name` またはID |
| `routes` | `[]` | 宛先: `{name, url, lane, aliases, note?, regex?, keyword?}` |
| `chat_url` | `""` | シグナル振り分け／単一チャット構成での固定宛先 |
| `require_launch_record` | `true` | 一致する起動記録のない報告を保留する。`false` ではrouteのregex/keywordによるシグナル振り分けにフォールバック（非推奨） |
| `forward_format` | `"link"` | `"link"` = 起動キー＋Slackパーマリンク（全文にフォールバック）。`"full"` = 5項目＋キー |
| `exclude_bots` | `true` | botの投稿を無視する… |
| `allow_bot_users` | `[]` | …ただしこれらのbotユーザーIDは除く（例: 報告を投稿するbot） |
| `keyword` / `from_user` | `""` | 任意のメッセージフィルタ |
| `poll_seconds` | `60` | daemonのポーリング間隔 |
| `headless` / `offscreen` | `false` / `false` | 送信ウィンドウのモード（セットアップ参照） |
| `zip_prefix` | `"WORK-"` | ZIP名の完全一致照合に使う接頭辞 |
| `key_prefixes` | `[]` | コア包含照合のため起動キーから取り除く接頭辞 |
| `min_core_length` | `12` | コア包含に必要な最小コア長 |
| `int_match_lanes` | `null`（全レーン） | INT番号照合を許可するレーン |
| `exact_only_lanes` | `[]` | 完全一致照合のみを許可するレーン |
| `no_alias_lanes` | `[]` | 宛先切り替え時にエイリアスを破棄するレーン |
| `lane_patterns` | `[]` | 追加のレーン判定: `[{lane, regex}]`。汎用ルールより先に確認 |
| `report_labels` | 日本語＋英語の既定値 | 報告フィールドごとのラベル variants（`result`, `pr`, `filename`, `url`, `sha256`） |
| `launch_labels` | 日本語＋英語の既定値 | 起動記録フィールドごとのラベル variants（`key`, `dest`, `lane`, `turn_id`） |
| `slack_token_env` | — | Slackトークンを保持する代替環境変数の名前 |

## テスト

```bash
python tests/test_matching.py   # or: pytest tests/
```

合成ケースで、完全一致／INT／コア照合、最終結果の文に対するZIP-INTの
優先、`-R<n>` 再起動トークン、曖昧／消費済み／レーン矛盾の保留、
ID断片／未登録宛先の保留、5項目抽出（`個別URL` というラベル表記や、
不正なファイル名欄を含む）、送信結果不明の状態をカバーしています。
実Slack／実ChatGPTに対するライブテストは行っていません。照合と状態管理の
ロジックは合成テストのみで検証しています。

## 制限と正直な注意点

- **ChatGPTのUI自動操作はグレーな領域です。** これは自分のマシンで、
  自分のログイン済みブラウザを使って、自分の会話に対してChatGPTの
  Web UIを操作するものです。公式APIではなく、自動アクセスはOpenAIの
  規約に抵触する可能性があります。自己責任で、人間的な規模で使って
  ください。
- **ヘッドレスは実質ブロックされます。** Cloudflareのbotチェックのため
  です。offscreen＋最小化が回避策で、一瞬ウィンドウが表示されます。
- **macOS／launchd中心です。** daemonのセットアップはmacOS専用です。
  それ以外の環境では、自分のsupervisorの下で
  `watch_slack.py --daemon` を実行してください。
- **UIセレクタは壊れます。** ChatGPTがフロントエンドを変更したときです。
  送信側は複数のセレクタ候補をポーリングし、失敗時に `debug.png` を
  保存します。
- **リンク形式は前提があります。** ChatGPTがSlackパーマリンクを読める
  こと（Slack連携）です。そうでなければ `"forward_format": "full"` を
  使ってください。
- ページングには1回のポーリングあたり200件×20ページの上限があります。
  それを超えた場合は、欠けた区間を黙って飛ばすのではなく、警告を
  ログに残して読み取り位置の前進を止めます。
- 到達確認は設計上、手動です。「送信済み」≠「到達して読める」です。

## ライセンス

MIT — [LICENSE](LICENSE) を参照してください。
