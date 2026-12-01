# Mac mini を軽くする係

使い終わって残った Codex の待機処理を、1時間ごとに調べる係です。Python 3 の標準の部品だけを使います。外の部品を入れる必要はありません。

`app-server-broker.mjs serve` が引数にある処理を出発点に、その子・孫をまとめて「木」として調べます。次の条件をすべて満たした木だけに、終了を求めます。

- broker が始まってから **6時間を超えている**。
- 木全体の CPU 時間の増え方が、20秒間で **0.05秒未満**。
- 同じ調査をもう一度して、両方で条件を満たす。
- 調査中に、木の処理番号・起動時刻・引数が変わっていない。
- 木の中に Chrome、Google Chrome、大文字の Claude（Claude.app を含む）、CLI の `claude` がない。

CLI は引数を単語に分け、`claude` または末尾が `/claude` のものを守ります。小文字の `.claude` 設定フォルダだけでは CLI と見なしません。引数が読めないときは残します。

CPU 時間が減った木、子が増減した木、起動時刻を確認できない木も残します。係自身、pid 1、木の外の処理は止めません。親が pid 1 の処理は broker だけを対象にします。

終了を求める前にも、一覧と起動時刻を確かめます。まず TERM を送り、30秒待ちます。まだ残る処理は、起動時刻と引数の両方が同じと確認できたときだけ KILL を送ります。待っている間に Chrome や Claude が加わった木にも KILL を送りません。

CPU が静かでも、作業を待っている最中ということはあります。これは「使い終わった」ことを完全に証明する仕組みではありません。また、確認から合図を送るまでのごく短い間の入れ替わりは、Python と ps だけでは完全には防げません。あいまいな場合は残すようにしています。

## まず試す

この操作では処理を止めません。20秒の測定を2回するので、通常は約40秒かかります。

```sh
cd /Users/masashi/クロードコード/macmini-keiryo
/Library/Frameworks/Python.framework/Versions/3.13/bin/python3 macmini_keiryo.py --dry-run
```

候補の組数・個数・合計メモリの目安だけを表示します。MB は ps の RSS（KB）を1024で割った値です。共有メモリも数えるため、実際に空く量とは違うことがあります。試すだけでも記録を1行書き、係の例外があれば通知します。

必要なら、測る間隔と TERM の待ち時間を変えられます。

```sh
python3 macmini_keiryo.py --dry-run --interval 20 --cpu-threshold 0.05 --term-wait 30
```

間隔を短くすると、動いている処理を見落としやすくなります。通常は既定の値を使ってください。自動実行では引数を付けず、既定の値を使います。

## 入れ方

以下は、入れる担当の人が実行する手順です。このリポジトリを作る作業では launchctl を実行していません。

まず、指定の Python があることを確認します。

```sh
/Library/Frameworks/Python.framework/Versions/3.13/bin/python3 --version
```

続いて、ログの場所を先に作り、設定を置きます。launchd は `~` を広げないため、plist のパスはすべて絶対パスです。この設定は masashi さんの Mac 用です。

```sh
mkdir -p "$HOME/Library/Logs/macmini-keiryo" "$HOME/Library/LaunchAgents"
cp /Users/masashi/クロードコード/macmini-keiryo/com.humanrelations.macmini-keiryo.plist "$HOME/Library/LaunchAgents/"
plutil -lint "$HOME/Library/LaunchAgents/com.humanrelations.macmini-keiryo.plist"
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.humanrelations.macmini-keiryo.plist"
```

登録直後には動きません（`RunAtLoad` は false）。ログイン中、1時間ごとに動きます。スリープ中は正確に1時間ごとの実行にはなりません。同時に別の係が動いていれば、今回は見送ります。

登録状態は次で見られます。

```sh
launchctl print "gui/$(id -u)/com.humanrelations.macmini-keiryo"
```

## 止め方

自動実行を止めるには、次を実行します。

```sh
launchctl bootout "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.humanrelations.macmini-keiryo.plist"
```

次のログインでも動かさない場合は、登録解除のあとに設定ファイルも取り除きます。ログや Codex の設定は消しません。

```sh
rm "$HOME/Library/LaunchAgents/com.humanrelations.macmini-keiryo.plist"
```

## 記録の見方

```sh
tail -n 20 "$HOME/Library/Logs/macmini-keiryo/run.log"
tail -n 20 "$HOME/Library/Logs/macmini-keiryo/launchd.log"
```

`run.log` は1回につき1行です。時刻、見つかった broker の全部の組数、停止を求めた組数・個数、約MB、`sysctl vm.swapusage` の使用量を書きます。「停止」は TERM を送った数であり、終了が済んだ保証ではありません。試すだけのときや重複実行を見送ったときは停止数を0と記録します。例外で集計が終わらなかったときも0になり、スワップを読めなかったときは「不明」です。

引数の中身、処理の名前、パスは記録しません。1MBを超えると、古い側の約半分を捨てます。`launchd.log` には短い実行結果を出します。このファイルの自動整理は行いません。

## 失敗のお知らせ

係そのものが例外で失敗したときだけ、Chatwork「アプリのエラー（すべて）」に知らせます。終了番号は、成功・見送りが0、係の失敗が1、引数の間違いが2です。

通知には例外の種類と時刻だけを書き、例外の詳しい中身・引数・パスは書きません。送信は次の既存の道具を使います。

```text
python3 /Users/masashi/クロードコード/chatwork-send/cw.py send 450349792 本文のファイル
```

`CHATWORK_ERROR_ROOM_ID` があれば、その値を送り先に使います。LaunchAgent に渡す場合は、plist の `EnvironmentVariables` にこの変数を設定してください。通常のターミナルで export しただけでは、自動実行に渡るとは限りません。

通知した日の印は `~/Library/Logs/macmini-keiryo/error-notice-day` に置きます。送信に失敗しても、同じ日に再送しません。日付は Mac の現地時刻です。候補がないときや、ふつうに停止を求めたときには通知しません。鍵やパスワードはこの係に保存しません。

## 試験

```sh
cd /Users/masashi/クロードコード/macmini-keiryo
python3 -m unittest discover -s tests
```

作り物の ps 出力だけを読みます。kill と通知の送信は試験用のものに差し替えており、本物の処理を止めたり Chatwork に送ったりしません。本物の資料や `~/.codex` のファイルも開きません。
