#!/bin/sh
set -eu

if [ "${1:-}" = "--" ]; then
  shift
fi
if [ "$#" -eq 0 ]; then
  echo "usage: vpn [--] command [args...]" >&2
  exit 2
fi

proxy=http://127.0.0.1:25345
no_proxy="localhost,127.0.0.1,::1,.local,.ts.net,100.64.0.0/10,100.100.100.100,.anthropic.com,claude.ai,claude.com,api.deepinfra.com,api.deepseek.com,api.experientiallabs.ai,openrouter.ai,api.moonshot.ai,api.moonshot.cn,api.kimi.com,api.z.ai"

export HTTPS_PROXY=$proxy
export HTTP_PROXY=$proxy
export ALL_PROXY=$proxy
export https_proxy=$proxy
export http_proxy=$proxy
export all_proxy=$proxy
export NO_PROXY=$no_proxy
export no_proxy=$no_proxy

exec "$@"
