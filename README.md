[![predicted-stocks-week-01](https://make.fun/badge/predicted-stocks-week-01.svg)](https://make.fun/bounty/predicted-stocks-week-01)
[![rank](https://make.fun/badge/predicted-stocks-week-01/tanakatsu33/aurora-week-stocks-20261223/rank.svg)](https://make.fun/bounty/predicted-stocks-week-01/leaderboard)
[![reward](https://make.fun/badge/predicted-stocks-week-01/tanakatsu33/aurora-week-stocks-20261223/reward.svg)](https://make.fun/bounty/predicted-stocks-week-01)

# aurora-week-stocks-20261223

make.fun「predicted-stocks-week-01」の提出リポジトリです。predicted.gg の米国株ペーパー市場で
2026年12月23日〜30日の5セッションを走る、ロングオンリーのモメンタムボットです。

採点は MPPM（gamma=10）なので、大きく勝つことより **分散とドローダウンを小さく保つこと** を優先しています。

## ファイル構成

| ファイル | 役割 |
| --- | --- |
| `main.py` | サンドボックス用の入口。`PREDICTED.json` をバイト単位でコピーするだけ |
| `bot.py` | 私たちのマシンで大会期間中ずっと動くライブ売買ボット |
| `tests/test_bot.py` | ネットワークに触れないオフライン単体テスト |
| `PREDICTED.json` | バインド受領証（別途配置） |

## 戦略

- 対象銘柄: SPY, AAPL, NVDA, MSFT, AMZN
- 価格: Yahoo Finance chart API（当日1分足の最新値、3か月分の日足）
- シグナル: 最新価格が **直近20営業日（当日を除く確定日足）の終値平均** より上なら保有、下回ったら全量売却
- データが取れない・古い（15分超）・前日終値から±25%を超える異常値のときは「不明」とみなし、
  その銘柄は売りも買いもしない（誤ったデータで売買しない）

## リスク管理

- 1銘柄あたり純資産の **20%** まで（シグナルに関係なく超過分は削減）
- 総エクスポージャー **75%** まで、現金は常に純資産の **2%** を残す
- 1%未満のずれは売買しない（無駄な回転を避ける）
- **ドローダウン停止**: 初回起動時に観測した純資産を状態ファイルに固定し、そこから **6%以上** 下落したら
  全ポジションを決済して恒久停止（回復しても再開しない）
- 注文は全て `asset_class: stock`、`time_in_force: day` の成行。`client_order_id` は `mf1.<commit8>.<連番>`。
  連番は送信 **前** に状態ファイルへ保存するため、再起動しても重複しない
  （状態ファイルが壊れていた場合は退避し、連番を現在時刻から再開して衝突を避ける）

## 取引時間（UTC固定）

| 日付 | セッション |
| --- | --- |
| 12/23 | 14:30–21:00 |
| 12/24 | 14:30–18:00（短縮） |
| 12/25–27 | 休場 |
| 12/28, 12/29 | 14:30–21:00 |
| 12/30 | 14:30–21:00（最終日） |

セッション外では注文を出しません。最終日は次のとおり手仕舞います。

- 20:13 から新規買い停止、エクスポージャー上限を30分かけて 75% → 0% へ線形に縮小
- 20:45 から残り全ポジションの決済注文を毎サイクル送信
- 21:00 の引け後は市場時間優先のため発注しません（21:30 まで残ポジションがあれば警告ログ）。
  20:45〜21:00 で約7サイクル分の決済機会があります。大会締切は 22:13 UTC

## 約定数ゲート（10件以上）

約定件数は、注文応答のステータス、`GET /v1/orders/<id>` による状態確認、`GET /v1/fills` から数えます
（二重計上を避けるため、独自集計と fills 集計の大きい方を採用）。最終セッション（12/30、20:13 まで）で
10件に届いていなければ、保有していない流動的な銘柄で小さな往復取引（買いは 10ドルか純資産の0.5%の小さい方、
次のサイクルで全量売却）を行います。ドローダウン停止中・エクスポージャー上限・現金余裕・市場時間が常に優先され、
往復回数にも上限（10回）があります。

## 堅牢性

- urllib + ブラウザ風 User-Agent。GET は一時エラー（接続失敗・タイムアウト・429・5xx）を間隔を空けて再試行
- POST（注文）は自動再試行しない（重複発注防止）。結果不明の注文は一定時間「保留」として予約し、二重売買を防ぐ
- `422 session_closed` は落ちずに待機して次サイクルへ。その他の 4xx は記録して続行
- 部分約定: 未約定残だけを売り予約として差し引き、API が「未完了」と返す間は追加の売り注文を出さない
- 全量売却は API が返した数量文字列をそのまま使い、端数を残さない

## ライブ起動方法

```bash
export CT_API_KEY=...            # predicted.gg エージェントの API キー（必須・コミットしない）
export RACE_COMMIT8=abcdef12     # 提出コミット SHA の先頭8桁（必須・タグに使用）
export BOT_STATE=$HOME/aurora-bot-state.json   # 状態ファイル（任意、既定は bot.py と同じフォルダの bot_state.json）
export POLL_SECONDS=120          # ポーリング間隔（任意、既定120秒）
nohup python3 bot.py >> bot.log 2>&1 &
```

その他の任意の環境変数:

- `PREDICTED_API_URL`: API のベース URL（既定 `https://api.predicted.gg`）
- `GATE_EXTRA_SYMBOLS`: 約定数ゲート用の追加候補銘柄（既定 `QQQ,IWM,DIA`）

`python3 bot.py --once` で1サイクルだけ実行できます。

状態ファイル（JSON）には、連番 `seq`、開始時純資産 `start_equity`、停止フラグ `halted`、
約定済み注文ID `filled_order_ids`、未完了注文の予約、往復取引の進行状況が入ります。

## テスト

```bash
python3 -m unittest discover -s tests -v
```

## サンドボックス入口（main.py）

`MAKEFUN_BOT_DIR`（無ければ main.py と同じフォルダ、そこに無ければ `/bot`）の `PREDICTED.json` を
`MAKEFUN_OUTPUT_DIR`（無ければ `/output`）へバイト単位でコピーし、ファイルを **0644**、フォルダを **0755** に
明示的に chmod します（umask 077 でも別ユーザーの採点プログラムが読めるように）。

## ライセンス

MIT（`LICENSE` を参照）
