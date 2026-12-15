# NAS の準備

例は Synology。SMB で共有できるフォルダなら他の NAS でも同じ。

## フォルダ

共有フォルダの中に次を作る（場所は自由。以下 `MetaGlasses/` と書く）。

```
MetaGlasses/
├── media/            iPhone が原本と manifest を置く
├── _status/          確認役（Raspberry Pi）が一覧と報告を置く
│   └── deleted/      iPhone が「消した記録」を置く
└── _captions/        説明文（任意）
```

## 消えても戻せるようにする（必須）

iPhone から消したあとは NAS が唯一のコピーになる。削除を使う前に次を有効にする。

- 共有フォルダのごみ箱
- スナップショット、または別ディスク・クラウドへのバックアップ

## アカウント

iPhone と Raspberry Pi が使う NAS のユーザーを用意する。Raspberry Pi 側は原本を読み取り専用でマウントするので、
同じユーザーでよい（書き込み先はマウントとコードの両方で `_status/` と `_captions/` に限る）。
