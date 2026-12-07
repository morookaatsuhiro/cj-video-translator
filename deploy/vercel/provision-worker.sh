#!/usr/bin/env bash
set -euo pipefail
cd /vercel
test -f studio/worker.py
mountpoint -q /mnt/cjvmt-results
sudo install -d -o ubuntu -g ubuntu /mnt/cjvmt-results/jobs
sudo apt-get -qq update
sudo env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends ffmpeg curl ca-certificates build-essential pkg-config libsndfile1 libgl1 libegl1 fonts-noto-cjk unzip
curl -fsSL --retry 3 https://astral.sh/uv/install.sh | sh
export PATH="$HOME/.local/bin:$PATH"
uv python install 3.12
test -x /vercel/venv/bin/python || uv venv --python 3.12 /vercel/venv
uv pip install --python /vercel/venv/bin/python 'typer>=0.15,<1' 'PyYAML>=6,<7' 'pydantic>=2,<3' 'jinja2>=3,<4' 'numpy>=1.26,<2' 'httpx>=0.27,<1' 'websockets>=13,<18' 'fastapi>=0.115,<1' 'uvicorn>=0.32,<1' python-multipart pillow python-dotenv faster-whisper soundfile scipy 'opencv-contrib-python==4.11.0.86' 'mediapipe==0.10.21' 'pyworld==0.3.5' 'setuptools<81'
cd /vercel/studio
mkdir -p .cache/speaker-model
cd .cache/speaker-model
zoo=https://media.githubusercontent.com/media/opencv/opencv_zoo/48b10fa505aeb51fbd127fc60a5c660040e823b7/models
curl -fsSL --retry 3 "$zoo/face_recognition_sface/face_recognition_sface_2021dec.onnx" -o face_recognition_sface_2021dec.onnx
curl -fsSL --retry 3 "$zoo/face_detection_yunet/face_detection_yunet_2023mar.onnx" -o face_detection_yunet_2023mar.onnx
curl -fsSL --retry 3 https://storage.googleapis.com/mediapipe-models/face_landmarker/face_landmarker/float16/1/face_landmarker.task -o face_landmarker_v1.task
sha256sum -c <<'HASH'
8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4  face_detection_yunet_2023mar.onnx
64184e229b263107bc2b804c6625db1341ff2bb731874b0bcc2fe6544e0bc9ff  face_landmarker_v1.task
0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79  face_recognition_sface_2021dec.onnx
HASH
cd /vercel/studio
CJVMT_WORKER_HOST=localhost CJVMT_PORTAL_HOST=localhost CJVMT_SIGNING_KEY=install-check PYTHONPATH=src /vercel/venv/bin/python -c "import worker, cv2, mediapipe, pyworld"
uv cache clean
sudo apt-get clean
