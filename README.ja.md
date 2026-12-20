# agentcore-openfga

**agentcore-openfga** は、Amazon Bedrock AgentCore Gateway のツール呼び出しを OpenFGA で認可するための小さなライブラリと Lambda インターセプターです。

* `tools/call` ごとに、設定したルールに従って OpenFGA の Check（複数なら BatchCheck）を実行します。ツール単位（`tool:{tool}` の `can_call`）、引数から作るリソース単位（`document:{args.document_id}` の `viewer` など）、エージェント（OAuth クライアント）単位のチェックを組み合わせられます。
* RESPONSE インターセプターで `tools/list`（と組み込みのセマンティック検索ツールの結果）を、そのユーザーが呼べるツールだけに絞ります。
* OpenFGA のエラー、ID の欠落、不正なイベント、設定ミスはすべて拒否になります（fail closed）。
* JWT の署名検証はゲートウェイの CUSTOM_JWT オーソライザーに任せています。AWS_IAM 認証のゲートウェイでは `FGA_IDENTITY_SOURCE=iam` を使ってください。
* 権限の関係データをすでに OpenFGA で持っているチーム向けです。AgentCore Policy（Cedar）とは併用でき、インターセプターは Cedar 評価より前に実行されます。
* 拒否レスポンスの形（JSON-RPC エラー、コード -32003）は AWS ドキュメントに明記がありませんが、実際の Gateway でそのままクライアントに届くことを確認しました（2026-12-20、CUSTOM_JWT 認証、Lambda ターゲット）。設定で変更できます。

詳細は英語の [README](README.md) を参照してください。

実機での検証の様子は、Zenn の記事「[プロンプトインジェクションされても権限の外に出さない：AgentCore Gateway × OpenFGA](https://zenn.dev/hardasn/articles/feabea41508b5a)」にまとめています。
