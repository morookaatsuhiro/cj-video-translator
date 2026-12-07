# Vercel 私人视频工作室

生产入口由一个 Vercel Function 提供。输入所有者密码后，入口通过项目的 OIDC 身份唤醒名为 `cjvmt-worker` 的 Sandbox，并向浏览器签发 60 秒有效的一次性授权。处理实例验证授权后设置有效期 12 小时的 Secure、HttpOnly Cookie。浏览器直接向处理实例上传视频、订阅任务和播放成片。所有任务文件都保存在挂载盘的 `jobs/`。百炼负责模型推理，FFmpeg 和人脸分析在沙箱内运行。

## 首次部署

以下命令从仓库根目录执行。先用 Vercel CLI 登录并在 `deploy/vercel` 下运行 `vercel link`，选择自己的 Hobby 项目。CLI 的 Sandbox 子命令也需登录同一账号。下面以项目名 `cjvmt-private` 为例。

```bash
vercel drives get-or-create cjvmt-results --max-size 1GiB --region iad1 --project cjvmt-private
vercel sandbox create --name cjvmt-worker --image vercel/sandbox/ubuntu --timeout 45m --vcpus 2 \
  --publish-port 6006 --region iad1 --mount cjvmt-results:/mnt/cjvmt-results:read-write \
  --snapshot-expiration none --keep-last-snapshots 1 --project cjvmt-private
bundle=$(mktemp)
git archive --format=tar.gz -o "$bundle" HEAD src configs pyproject.toml reports/figures \
  reports/eval_wmt25.md reports/eval_wmt26.md reports/final_report.md docs/demo_script.md docs/demo_media.md
vercel sandbox copy "$bundle" cjvmt-worker:/tmp/studio.tar.gz --project cjvmt-private
vercel sandbox exec --project cjvmt-private cjvmt-worker -- bash -c 'mkdir -p /vercel/studio && tar xzf /tmp/studio.tar.gz -C /vercel/studio'
vercel sandbox copy deploy/vercel/worker.py cjvmt-worker:/vercel/studio/worker.py --project cjvmt-private
vercel sandbox copy deploy/vercel/provision-worker.sh cjvmt-worker:/tmp/provision-worker.sh --project cjvmt-private
vercel sandbox exec --project cjvmt-private cjvmt-worker -- bash /tmp/provision-worker.sh
```

在项目的生产环境中，将私人访问密码、独立生成的会话签名密钥和北京地域的百炼 Key 设为 Sensitive 类型，再发布入口。

```bash
cd deploy/vercel
vercel env add CJVMT_OWNER_PASSWORD production --sensitive
openssl rand -hex 32 | vercel env add CJVMT_SESSION_SECRET production --sensitive
vercel env add OPENAI_COMPAT_API_KEY production --sensitive
vercel deploy --prod
```

## 使用和维护

手机和电脑都可以收藏同一个生产入口。每个浏览器首次进入时需要输入密码。如果在新设备上打开运行中的工作室首页，它会自动跳回固定登录页。沙箱休眠时，可直接打开生产入口唤醒工作室。

在生产入口登录，上传本人录制或已获授权的视频。网页单次上传上限为 100 MiB。一个任务还会写入提取音频、字幕和成片，可在工作室的存储管理中查看和清理占用。

Hobby 单个处理会话最长 45 分钟，从沙箱启动时起计算。已完成的视频和字幕在会话停止后保留。正在执行的任务可能被会话上限中断，再次从生产入口登录后可以查看历史任务或重新提交。转写、翻译和配音按百炼账户的实际额度计量。[Vercel Sandbox 额度](https://vercel.com/docs/sandbox/pricing)

更新网页入口后执行 `vercel deploy --prod`。更新 Python 代码时，将新打包的仓库文件及 `worker.py` 同步到沙箱；如有依赖变更，重新执行配置脚本。在没有进行中的任务时停止沙箱保存快照，下次登录会启动新进程。轮换任一生产密钥时，也需要重新部署入口并停止旧的沙箱会话。
