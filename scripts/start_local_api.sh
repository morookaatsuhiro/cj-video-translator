#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd -- "$ROOT"

override_host="${CJVMT_HOST:-}"
override_port="${CJVMT_PORT:-}"
if [[ -f "$ROOT/.env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source "$ROOT/.env"
  set +a
fi
[[ -n "$override_host" ]] && export CJVMT_HOST="$override_host"
[[ -n "$override_port" ]] && export CJVMT_PORT="$override_port"

export CJVMT_ASR_BACKEND="${CJVMT_ASR_BACKEND:-qwen_asr_api}"
export OPENAI_COMPAT_MODEL="${OPENAI_COMPAT_MODEL:-qwen3.5-omni-plus}"
export OPENAI_COMPAT_FAST_MODEL="${OPENAI_COMPAT_FAST_MODEL:-qwen-mt-plus}"
export OPENAI_COMPAT_TEXT_MODEL="${OPENAI_COMPAT_TEXT_MODEL:-qwen3.7-plus}"
export OPENAI_COMPAT_VISION_MODEL="${OPENAI_COMPAT_VISION_MODEL:-qwen3.7-plus}"

# Preserve clean LD_LIBRARY_PATH for isolated subprocesses (CosyVoice2 / speaker_worker).
export CJVMT_LOCAL_OMNI_LD_LIBRARY_PATH="${CJVMT_LOCAL_OMNI_LD_LIBRARY_PATH:-${LD_LIBRARY_PATH:-}}"
export CJVMT_KEEP_OMNI_RESIDENT="${CJVMT_KEEP_OMNI_RESIDENT:-0}"

# Ensure domestic DashScope API bypasses local overseas proxy if present.
case ",${NO_PROXY:-}," in
  *,dashscope.aliyuncs.com,*) ;;
  *) export NO_PROXY="${NO_PROXY:+${NO_PROXY},}dashscope.aliyuncs.com" ;;
esac
case ",${no_proxy:-}," in
  *,dashscope.aliyuncs.com,*) ;;
  *) export no_proxy="${no_proxy:+${no_proxy},}dashscope.aliyuncs.com" ;;
esac

# Append CUDA 12 user-space libraries from .venv or .cache/cosyvoice-env (if present) for faster-whisper / CTranslate2.
cuda_base="${CJVMT_CUDA12_PACKAGES:-}"
if [[ -z "$cuda_base" ]]; then
  for candidate in \
    "$ROOT"/.venv/lib/python*/site-packages/nvidia \
    "$ROOT"/.cache/cosyvoice-env/lib/python*/site-packages/nvidia; do
    if [[ -d "$candidate/cublas/lib" ]]; then
      cuda_base="$candidate"
      break
    fi
  done
fi

if [[ -n "$cuda_base" && -d "$cuda_base" ]]; then
  extra_libs=()
  for sub in cublas/lib cudnn/lib cuda_runtime/lib; do
    if [[ -d "$cuda_base/$sub" ]]; then
      extra_libs+=("$cuda_base/$sub")
    fi
  done
  if [[ ${#extra_libs[@]} -gt 0 ]]; then
    joined="$(IFS=:; echo "${extra_libs[*]}")"
    export LD_LIBRARY_PATH="$joined${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
  fi
fi

exec "$ROOT/.venv/bin/cjvmt" realtime --input file_sim --backend openai_compat --host "${CJVMT_HOST:-127.0.0.1}" --port "${CJVMT_PORT:-6006}" "$@"
