'use strict';

class LiveAudioPlayer {
  constructor(sampleRate = 24000) {
    this.sampleRate = sampleRate;
    this.ctx = null;
    this.gain = null;
    this.nextTime = 0;
    this.muted = false;
    this.activeSources = new Set();
  }
  _ensureContext() {
    if (!this.ctx) {
      const Ctx = window.AudioContext || window.webkitAudioContext;
      this.ctx = new Ctx({sampleRate: this.sampleRate});
      this.gain = this.ctx.createGain();
      this.gain.gain.value = this.muted ? 0 : 1;
      this.gain.connect(this.ctx.destination);
      this.nextTime = this.ctx.currentTime + 0.05;
    }
    if (this.ctx.state === 'suspended') {
      void this.ctx.resume().catch(() => {});
    }
  }
  setMuted(muted) {
    this.muted = Boolean(muted);
    if (this.gain) this.gain.gain.value = this.muted ? 0 : 1;
  }
  isPlaying() {
    if (!this.ctx || this.muted) return false;
    return this.activeSources.size > 0 || this.ctx.currentTime < this.nextTime + 0.08;
  }
  enqueue(pcmBase64, sampleRate = 24000) {
    if (!pcmBase64) return;
    if (sampleRate && sampleRate !== this.sampleRate && !this.ctx) this.sampleRate = sampleRate;
    this._ensureContext();
    const binary = atob(pcmBase64);
    const sampleCount = Math.floor(binary.length / 2);
    if (sampleCount <= 0) return;
    const bytes = new Uint8Array(sampleCount * 2);
    for (let i = 0; i < bytes.length; i++) bytes[i] = binary.charCodeAt(i);
    const view = new DataView(bytes.buffer);
    const rate = sampleRate || this.sampleRate;
    const buffer = this.ctx.createBuffer(1, sampleCount, rate);
    const channel = buffer.getChannelData(0);
    for (let i = 0; i < sampleCount; i++) {
      channel[i] = view.getInt16(i * 2, true) / 32768;
    }
    const source = this.ctx.createBufferSource();
    source.buffer = buffer;
    source.connect(this.gain);
    const now = this.ctx.currentTime;
    const startAt = Math.max(now + 0.03, this.nextTime);
    this.nextTime = startAt + buffer.duration;
    this.activeSources.add(source);
    source.onended = () => { this.activeSources.delete(source); };
    source.start(startAt);
  }
  stop() {
    for (const source of this.activeSources) {
      try { source.stop(); } catch {}
    }
    this.activeSources.clear();
    if (this.ctx) {
      void this.ctx.close().catch(() => {});
      this.ctx = null;
      this.gain = null;
    }
    this.nextTime = 0;
  }
}

class WebcamCapture {
  static async open(settings, video, options = {}) {
    if (!window.isSecureContext || !navigator.mediaDevices?.getUserMedia) {
      throw Error('摄像头需通过 HTTPS 或 localhost 打开。');
    }
    const audio = new AudioContext({sampleRate: settings.rate});
    let stream;
    try {
      if (audio.sampleRate !== settings.rate) throw Error('此浏览器无法提供所需的音频采样率。');
      await audio.resume();
      stream = await navigator.mediaDevices.getUserMedia({
        video: {width: {ideal: 720}, frameRate: {ideal: 30, max: 30}},
        audio: {
          echoCancellation: Boolean(options.simultaneous),
          noiseSuppression: Boolean(options.simultaneous),
          autoGainControl: false,
        },
      });
      await audio.audioWorklet.addModule('/assets/pcm-worklet.js?v=20261130-3');
      video.srcObject = stream;
      video.muted = true;
      await video.play();
      return new WebcamCapture(settings, video, audio, stream, options);
    } catch (error) {
      stream?.getTracks().forEach(track => track.stop());
      await audio.close();
      video.srcObject = null;
      video.muted = false;
      throw error;
    }
  }
  constructor(settings, video, audio, stream, options = {}) {
    this.settings = settings;
    this.simultaneous = Boolean(options.simultaneous);
    this.echoGuard = options.echoGuard ?? this.simultaneous;
    this.micPaused = false;
    this.onLevel = options.onLevel || null;
    this.isTtsPlaying = options.isTtsPlaying || null;
    this.video = video;
    this.audio = audio;
    this.stream = stream;
    this.canvas = document.createElement('canvas');
    this.pending = Promise.resolve();
    this.queued = 0;
    this.sent = 0;
    this.nextFrame = 0;
    this.closed = false;
    this.ws = null;
    this._flushResolver = null;
    if (typeof MediaRecorder !== 'undefined') {
      const mimeType = ['video/webm;codecs=vp8,opus', 'video/mp4', 'video/webm'].find(type => MediaRecorder.isTypeSupported(type));
      if (mimeType) this.recorder = new MediaRecorder(stream, {mimeType, videoBitsPerSecond: 1_250_000});
    }
  }
  attachWebSocket(ws) {
    this.ws = ws;
  }
  setEchoGuard(enabled) {
    this.echoGuard = Boolean(enabled);
  }
  setMicPaused(paused) {
    this.micPaused = Boolean(paused);
  }
  notifyFlushed() {
    if (this._flushResolver) {
      this._flushResolver();
      this._flushResolver = null;
    }
  }
  start(job, onFailure, onLimit) {
    this.job = job;
    this.source = this.audio.createMediaStreamSource(this.stream);
    this.processor = new AudioWorkletNode(this.audio, 'cjvmt-capture', {
      channelCount: 1,
      channelCountMode: 'explicit',
      processorOptions: {
        chunk: this.settings.chunk,
        multiplier: this.simultaneous ? 3 : 8,
      },
    });
    this.processor.port.onmessage = ({data}) => {
      if (this.closed || this.failure) return;
      if (this.queued >= 16) {
        this.failure = Error('摄像头上传出现积压，会话已结束。');
        onFailure(this.failure);
        return;
      }
      // Compute live mic RMS level for VU meter + check acoustic feedback echo-guard
      const pcmView = new Int16Array(data);
      let sumSq = 0;
      for (let i = 0; i < pcmView.length; i += 4) {
        const s = pcmView[i] / 32768;
        sumSq += s * s;
      }
      const rms = Math.sqrt(sumSq / Math.max(1, Math.ceil(pcmView.length / 4)));
      const echoSuppressed = this.echoGuard && Boolean(this.isTtsPlaying?.());
      const suppressed = this.micPaused || echoSuppressed;
      this.onLevel?.(rms, suppressed, this.micPaused);
      const payloadPcm = suppressed ? new ArrayBuffer(data.byteLength) : data;

      this.sent += payloadPcm.byteLength / 2;
      const frame = this.sent >= this.nextFrame ? this.picture() : null;
      if (frame) this.nextFrame += this.settings.rate / this.settings.framesPerSecond;
      this.queued++;
      this.pending = this.pending.then(async () => {
        if (this.failure || this.serverFinished) return;
        const header = new ArrayBuffer(4);
        new DataView(header).setUint32(0, payloadPcm.byteLength, true);
        const picture = await frame;
        // Prefer full-duplex WebSocket binary frame when open (zero HTTP round-trip blocking!)
        if (this.ws && this.ws.readyState === WebSocket.OPEN) {
          const picBuf = picture ? await picture.arrayBuffer() : null;
          const total = 4 + payloadPcm.byteLength + (picBuf ? picBuf.byteLength : 0);
          const packet = new Uint8Array(total);
          packet.set(new Uint8Array(header), 0);
          packet.set(new Uint8Array(payloadPcm), 4);
          if (picBuf) packet.set(new Uint8Array(picBuf), 4 + payloadPcm.byteLength);
          this.ws.send(packet.buffer);
          return;
        }
        const body = new Blob(picture ? [header, payloadPcm, picture] : [header, payloadPcm]);
        const response = await fetch(`/api/jobs/${job}/capture`, {method: 'POST', body, signal: AbortSignal.timeout(8000)});
        const status = await response.json();
        if (!response.ok) throw Error(status.detail || '摄像头上传失败。');
        this.serverFinished = status.finished;
        if (status.finished && !this.closed) onLimit();
      }).catch(error => {
        this.failure = error;
        onFailure(error);
      }).finally(() => { this.queued--; });
    };
    if (this.recorder) {
      const chunks = [];
      this.recording = new Promise(resolve => {
        this.recorder.ondataavailable = ({data}) => { if (data.size) chunks.push(data); };
        this.recorder.onstop = () => resolve(new Blob(chunks, {type: this.recorder.mimeType}));
        this.recorder.onerror = () => resolve(null);
        try { this.recorder.start(1000); } catch { resolve(null); }
      });
    }
    this.source.connect(this.processor).connect(this.audio.destination);
  }
  picture() {
    const video = this.video;
    if (!video.videoWidth || !video.videoHeight) return Promise.resolve(null);
    const scale = Math.min(1, this.settings.side / Math.max(video.videoWidth, video.videoHeight));
    this.canvas.width = Math.max(2, Math.floor(video.videoWidth * scale));
    this.canvas.height = Math.max(2, Math.floor(video.videoHeight * scale));
    this.canvas.getContext('2d').drawImage(video, 0, 0, this.canvas.width, this.canvas.height);
    return new Promise(resolve => this.canvas.toBlob(resolve, 'image/jpeg', .8));
  }
  async _flushWebSocket() {
    if (!this.ws || this.ws.readyState !== WebSocket.OPEN) return;
    await new Promise(resolve => {
      const timer = setTimeout(() => {
        this._flushResolver = null;
        resolve();
      }, 1200);
      this._flushResolver = () => {
        clearTimeout(timer);
        resolve();
      };
      try {
        this.ws.send(JSON.stringify({type: 'flush'}));
      } catch {
        clearTimeout(timer);
        this._flushResolver = null;
        resolve();
      }
    });
  }
  async close(onUpload) {
    if (this.closed) return this.ending;
    this.closed = true;
    this.ending = this.finish(onUpload);
    return this.ending;
  }
  async finish(onUpload) {
    this.processor?.disconnect();
    this.source?.disconnect();
    if (this.recorder?.state === 'recording') this.recorder.stop();
    this.stream.getTracks().forEach(track => track.stop());
    this.video.srcObject = null;
    this.video.muted = false;
    this.video.controls = true;
    await this.audio.close();
    await this.pending;
    await this._flushWebSocket();
    if (this.job) {
      const recording = await this.recording;
      const url = `/api/jobs/${this.job}/stop`;
      try {
        const response = recording?.size
          ? await uploadWithProgress(url, recording, onUpload, 30000)
          : await fetch(url, {method: 'POST', signal: AbortSignal.timeout(30000)});
        if (!response.ok) throw Error('连续回放上传失败，已切换到抽帧回放。');
      } catch (error) {
        await fetch(url, {method: 'POST', signal: AbortSignal.timeout(5000)});
        throw error;
      }
    }
  }
}
