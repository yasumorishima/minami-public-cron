# CLAUDE.md — minami-public-cron

南高 OB 会のサイト（private の `yasumorishima/minami-baseball-ob`）のための GitHub Actions だけを置く public リポジトリです。
**運用の正本は private 側の `CLAUDE.md`**。ここには、この repo を触るときに要ることだけを書きます。

## 守ること
- **Actions のログは誰でも読める**。氏名・メールなど個人の情報が出る処理を置かない。ログに出すのは UID の先頭 8 桁と期まで。`client_payload` の個人情報を step の `env:` に入れない（ログの見出しに平文で出る）。
- 秘密は Secrets だけ。値を `echo` しない（トークンは `::add-mask::`）。
- `health-check.yml` は **CRLF**（他は LF）。書き換えで全行の差分にしない。
- `member-request.yml` は申請者の氏名とメールをイベントのファイルから読み、ジョブの最初に `::add-mask::` で登録している（2026-10-24 まで env に入れていた）。この形を崩さない。
- 監視（`health-check.yml` / `scripts/`）は `yokohama-funnies-public-cron` に同じ写しがある＝**片方だけ直さない**。
- `check-current-team.yml` は 2026-10-25 に削除（止めてあったが、サイト repo のコードを鍵つきで走らせる形だった。本番は private 側）。戻さない。
- README の Workflows 表は自動では更新されない。workflow を足したら表も直す。
- `sync-roles.yml` の `cron:` 行は **App（bot）が最後に書いた**（2026-11-10）。定期実行の失敗通知は cron 行を最後に書いた人に届くので、GitHub 側の障害（ジョブが 1 本も作られない失敗など）が人へのメールにならない。⛔ **cron 行を人の手で変えない**（変えると通知が人に戻る）。変えるときは `one-off-bot-owns-cron.yml`（使った後に削除・git 履歴にある）と同じ形で App に書かせる。本当の故障は `health-check.yml` が Issue とメールで知らせる。RPi5 からの 30 分おき起動は同日にやめた（RPi5 は止まることがある）＝監視の liveness は 14 時間。

## workflow
| file | 起動 | 役割 |
|---|---|---|
| `member-request.yml` | `repository_dispatch` | 入会申請から private repo に `config/members/<uid>.yml` の PR を作り、`user_roles` の承認待ち行（氏名・期）を書く |
| `sync-roles.yml` | 10 分おき（実際に届くのは 1 日 3〜5 回）・手動・dispatch | private repo の `config/members*.yml` を読んで role を同期。承認メールも |
| `health-check.yml` / `-ack.yml` | 毎時 / dispatch | 会員パイプラインの監視（異常時だけ private repo に Issue とメール） |
| `daily-message.yml` | 30 分おき | 「今日のひとこと」の API を呼ぶ |
| `keep-alive.yml` / `purge-deleted-photos.yml` / `warm-weather.yml` | 週 1 / 毎日 / 30 分おき | 休止防止 / 論理削除 7 日後の物理削除 / 天気キャッシュ |
| `update-readme-stats.yml` / `update-readme-insights.yml` | 毎月 1 日 / 毎日 | README の統計 / 公開 docs の参照元の図 |

## sync-roles の即時起動
- 会員承認の直後の即時同期は、private の実行役 `yasumorishima/site-ops` が `workflow_dispatch` で起動する（cloud セッションから直接は起動できない）。
- ⛔ `push` などブランチ上で動く起動条件を足さない（2026-10-24 にいったん足して戻した）。
- ⚠️ ただし、それだけでは鍵は守れない。cloud セッションがこの repo につながれていれば、ブランチに workflow を1 本足すだけで repo の Secrets（Supabase の service role キー・GitHub App の秘密鍵）を読める。⛔ **この repo を cloud につながない**（2026-10-25）。
- ⛔ **鍵を env に持つ step でサイト repo の clone のコードを走らせない。clone に書くのは秘密を含まない中身だけ**（2026-10-25。member-request の会員ファイル＝uid・role・期。README の数字は鍵のない step で書く）。サイトの README から読んだ値は数字か確かめてから使う（`sed` の置換や `$(( ))` に生のまま入れるとコードが走る）。clone の中身は cloud セッションが書き換えられる。python を clone の中で走らせるなら `python3 -P`（置かれた `yaml.py` 等を読まない）、サイトの checkout は `persist-credentials: false`、件数を取る鍵は `scripts/count-db-rows.sh` の step だけ、README は symlink なら止まる。サイトの README から他の README へ写す値は数字だけ。

## Session protocol
- 返答は日本語・です/ます。走らせていないこと・確かめていないことは書かない。
- 変更は PR で出し、checks を見てから自分で merge する。終わったら private 側 `CLAUDE.md` の Progress log に 1 行書く。

## 一時ファイルの置き方（2026-12-20）

- 一時ファイル（確認用スクリプト・画面写真・ログ・PR の本文の下書き）はリポジトリに置かず、セッションの一時フォルダ（クラウドは scratchpad、ローカルは決めた作業用フォルダ）に置く。
- 一時フォルダの直下にはファイルを置かない。`tasks/<作業名>/` を作り、その中だけに置く。何度も使う道具は `bin/`、終わった作業は `archive/` に移す。
- 一時フォルダの `README.md` にこの決まりを書いておき、作業の前に読む。

## 頼み方と確かめ方（2026-12-24）

- このリポジトリに別の決まりがあるときは、そちらを優先する。凍結した研究のコードや事前登録の手順は変えない。
- サブエージェントや定期実行に頼むときは、結果・範囲・根拠にするデータ・終わりの条件を書く。細かい手順は、外すと壊れるものだけ書く。
- 画面やアプリを変えたら、テストだけで済ませず、実際に動かして結果を見る。起動や確認に手間がかかるなら、動かして確かめた手順・操作の流れ・合格の条件・証拠の出し方を `.claude/skills/verify/SKILL.md` に残す（鍵や個人情報は書かない）。
- 速さや大きさを直すときは、先に数値の目標を決め、測って直すのを繰り返す。
- 判断を誤ったら、何を知っていれば正しくできたかを考え、このリポジトリの文書に足す。
