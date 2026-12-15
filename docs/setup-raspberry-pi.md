# Raspberry Pi 5 の準備

動作確認: Raspberry Pi 5（8GB）、Raspberry Pi OS（Debian 12 bookworm）、Python 3.11、ffmpeg 5.1。
外付けディスクは不要（状態 DB とログは microSD、原本は NAS 上）。追加の Python パッケージは不要。

## 1. 必要なもの

```bash
sudo apt install cifs-utils ffmpeg
```

## 2. NAS をマウントする（sudo）

原本のフォルダは読み取り専用、書き込む 2 つだけを別に読み書きでマウントする。値はすべて例。

```bash
# 認証情報（パスワードは画面にも履歴にも残さない）
sudo install -m 600 /dev/null /etc/example-nas.cred
read -rsp 'NAS password: ' P; echo
printf 'username=%s\npassword=%s\n' "your-nas-user" "$P" | sudo tee /etc/example-nas.cred >/dev/null; unset P

sudo mkdir -p /mnt/example-nas/MetaGlasses /mnt/example-nas-rw/MetaGlasses/_status /mnt/example-nas-rw/MetaGlasses/_captions
O=credentials=/etc/example-nas.cred,vers=3.0,uid=$(id -u),gid=$(id -g),soft,_netdev,nofail,x-systemd.automount
sudo tee -a /etc/fstab <<FSTAB
//nas.example.local/share/MetaGlasses          /mnt/example-nas/MetaGlasses              cifs ro,$O,file_mode=0444,dir_mode=0555 0 0
//nas.example.local/share/MetaGlasses/_status  /mnt/example-nas-rw/MetaGlasses/_status    cifs rw,$O,file_mode=0644,dir_mode=0755 0 0
//nas.example.local/share/MetaGlasses/_captions /mnt/example-nas-rw/MetaGlasses/_captions cifs rw,$O,file_mode=0644,dir_mode=0755 0 0
FSTAB
sudo systemctl daemon-reload && sudo systemctl restart remote-fs.target
```

確認:
- `touch /mnt/example-nas/MetaGlasses/media/x` が **失敗する**（読み取り専用）
- `touch /mnt/example-nas-rw/MetaGlasses/_status/x && rm $_` が成功する

## 3. 置いて試す

```bash
git clone <this repository> ~/meta-glasses-offload
cd ~/meta-glasses-offload
python3 -m unittest discover -s tests -t .      # 実データなしで通る
cp config.example config.env && nano config.env  # マウント先を書く
./deploy/run.sh && tail -n 3 ~/.local/share/meta-glasses-offload/run.log
```

## 4. 15 分ごとに動かす

```bash
(crontab -l 2>/dev/null; echo '*/15 * * * * $HOME/meta-glasses-offload/deploy/run.sh') | crontab -
```

- 失敗したときは `_status/deletable.txt` を空（`error=1`）にする。iPhone はそれを見て消さない。
- NAS が見えないとき（`media/` が無い）は何もせず終了コード 3。
- 止めるときは crontab の行を消す。一覧が更新されなくなり、2 時間後から iPhone は削除しなくなる。
