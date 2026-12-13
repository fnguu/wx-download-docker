#!/usr/bin/env bash
# 把当前目录推送到已经建好的 GitHub 仓库（默认 fnguu/wx-download-docker），推送后 Actions 自动开跑
#   用法: bash publish.sh
#   覆盖: REPO_SLUG=fnguu/other-repo bash publish.sh
set -euo pipefail

REPO_SLUG="${REPO_SLUG:-fnguu/wx-download-docker}"
cd "$(dirname "${BASH_SOURCE[0]}")"

[ -f Dockerfile ] && [ -f .github/workflows/build-image.yml ] || {
    echo "[x] 请在 wx-download-docker/github 目录内运行本脚本" >&2; exit 1
}

if [ ! -d .git ]; then
    git init -b main
fi
git add -A
git -c user.name="${GIT_NAME:-wx-download}" \
    -c user.email="${GIT_EMAIL:-wx-download@users.noreply.github.com}" \
    commit -m "build amd64 image via GitHub Actions" >/dev/null 2>&1 \
    || echo "没有新改动，直接推送"

if git remote get-url origin >/dev/null 2>&1; then
    echo "==> 推送到已有 origin: $(git remote get-url origin)"
    git push -u origin main
else
    echo "==> 添加远程并推送: https://github.com/${REPO_SLUG}.git"
    git remote add origin "https://github.com/${REPO_SLUG}.git"
    git push -u origin main
fi

cat <<TXT

推送完成。构建进度：https://github.com/${REPO_SLUG}/actions
首次构建约 10–15 分钟，完成后的拉取命令：
  docker pull ghcr.io/${REPO_SLUG%%/*}/wx_video_download:latest
TXT
