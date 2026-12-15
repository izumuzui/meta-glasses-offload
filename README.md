# meta-glasses-offload

スマートグラス（Meta AI アプリ）で撮った写真・動画が iPhone の容量を圧迫する問題を、
**NAS へ送る → Raspberry Pi 5 で壊れていないか確かめる → 確かめたものだけを本人の確認後に iPhone から消す**
という流れで解決する仕組みです。

- iPhone 側はショートカット 1 本（「Meta AI」アルバムを家の Wi-Fi で NAS へ送り、確認済みのものだけを消す）
- 確認役は Raspberry Pi 5（cron で 15 分ごと）。Python 標準ライブラリと ffmpeg だけで動く
- NAS の原本は一切書き換えない。消すのは iPhone 側だけで、必ず本人の確認（2 段）を通る

## しくみ

```mermaid
flowchart LR
  subgraph iPhone
    A["「Meta AI」アルバム"] --> S["ショートカット「メタグラス」"]
  end
  subgraph NAS["NAS  MetaGlasses/"]
    M["media/<br>原本 + manifest(SHA-256)"]
    L["_status/deletable.txt<br>消してよい一覧"]
    D["_status/deleted/<br>消した記録"]
  end
  subgraph Pi["Raspberry Pi 5（15 分ごと）"]
    C["metaoffload<br>ハッシュ照合 + デコード確認"]
  end
  S -- "① 原本 → manifest の順に保存" --> M
  M -- "② 読み取り専用で読む" --> C
  C -- "③ 一覧を書く" --> L
  L -- "④ 一覧を読み、確認のあと削除" --> S
  S -- "⑤ 消した記録" --> D
  D -- "⑥ 取り込んで一覧から外す" --> C
```

1. iPhone が原本を `media/<key>` に保存し、最後に `<key>.manifest.txt`（サイズと SHA-256）を保存する。manifest は「送り終えた」印。
2. Raspberry Pi が NAS 上のファイルの SHA-256 を manifest と照合し、ffmpeg でキーフレームまでデコードできるかを確かめる。
3. 確かめられたもの（かつ NAS 上で変わっていないもの）だけを `_status/deletable.txt` に `|key|` の形で書く。
4. iPhone のショートカットは一覧と一致した写真だけを集め、取り消せる確認と iOS の確認のあとに削除する。
5. 消した key を `_status/deleted/` に書く。Raspberry Pi が取り込み、一覧から外す。

`key` は `作成日時(yyyyMMdd_HHmmss)_名前.拡張子`。iPhone と Raspberry Pi の両方が同じ規則で作る。

## 安全のための決まり

| 決まり | どこで守るか |
|---|---|
| 原本（`media/`）に書かない | 読み取り専用マウント + `Layout.write_text_atomic` が `_status/` `_captions/` 以外への書き込みを拒否 |
| 一覧に載るのは「SHA-256 一致 + デコード成功 + 確認中に変化なし」だけ | `metaoffload/pipeline.py` |
| 失敗したら一覧を空にする（`error=1`） | `pipeline.run`。SIGTERM でも同じ |
| 古い一覧では消さない（2 時間）、未来の時刻の一覧でも消さない | 一覧の `valid_from` / `valid_until` と iPhone の時計を数値で比べる |
| 一覧に載っているものは 1 日ごとにハッシュを取り直す | 同じサイズ・更新時刻のままの破損も見つける |
| iPhone 側で壊れていたもの（ハッシュ一致・デコード不可）は送り直さず、要確認にする | `phone_copy_broken` |
| HEIC は ffmpeg に頼らずファイル構造（ISO-BMFF の箱が末尾で閉じるか）で確かめる | ffmpeg 5.1 は HEIC を読めない |
| 同じ key の写真が 2 枚あれば削除しない | ショートカット |
| 自動実行（Wi-Fi 接続時）では削除しない | ショートカットの入力「自動」で分岐 |

## ファイル

| パス | 中身 |
|---|---|
| `metaoffload/` | 確認処理（manifest、サイズ、SHA-256、デコード確認、一覧・報告の書き出し、削除記録の取り込み、任意の説明文） |
| `deploy/run.sh` | cron から呼ぶ実行スクリプト（`config.env` を読む） |
| `config.example` | 設定の見本（値はすべてダミー）。`config.env` にコピーして使う |
| `shortcuts/build.py` | iPhone ショートカット「メタグラス」を `.shortcut`（未署名の plist）として生成 |
| `shortcuts/sign-on-mac.sh` | Mac での署名（iOS は署名のないショートカットを取り込めない） |
| `tests/` | 単体テスト。実データは使わず、ffmpeg で作った合成動画で試す |
| `docs/` | NAS・Raspberry Pi・iPhone の準備 |

## 使い方

```bash
python3 -m unittest discover -s tests -t .    # テスト（ffmpeg が必要。実データ不要）
cp config.example config.env                  # マウント先を書く
./deploy/run.sh                               # 1 回動かす
python3 shortcuts/build.py                    # ショートカットを生成
```

準備の手順: [NAS](docs/setup-nas.md) → [Raspberry Pi 5](docs/setup-raspberry-pi.md) → [iPhone](docs/setup-iphone.md)

### 一覧の形式（`_status/deletable.txt`）

```
# generated=2025-01-01T12:30:00+09:00 count=2
# valid_from=202501011215 valid_until=202501011430
# summary count=2 bytes=410003456 waiting=0 attention=0
# 消せる: 2 件（410 MB）／確認待ち 0 件／要確認 0 件
|20250101_120000_video-1234_singular_display.mov|
|20250101_120500_photo-5678_singular_display_fullPicture.jpeg|
```

## 計測（作者の環境での一例）

Raspberry Pi 5（8GB、無線 LAN、microSD 起動）で、NAS 上の 19 件・2.6GB を初めて確認したとき:

| 項目 | 値 |
|---|---|
| 全体 | 約 4 分（254 秒） |
| SHA-256（NAS から読みながら） | 約 20MB/s |
| キーフレームのデコード確認 | 動画 1 秒あたり約 0.22 秒 |
| 最大メモリ | 約 350MB |
| 2 回目以降（変化なし） | 約 1 秒 |

厳密な測定ではありません（無線 LAN、1 回の計測）。

## 動作環境

- 確認役: Linux（Raspberry Pi OS 12 で確認）、Python 3.10 以上、ffmpeg/ffprobe、cifs-utils
- iPhone: iOS のショートカット App（取り込みで一部の設定が落ちることがあるので、手順書の「最初の確認」を必ず行う）
- 署名: macOS の `shortcuts` コマンド

## ライセンス

MIT License（[LICENSE](LICENSE) を参照）。
