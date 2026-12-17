/* ═══════════════════════════════════════════════
   NekoChat — tts.js: DeepSeek TTS 语音朗读
   每个 AI 消息下方的 🔊 按钮、自动朗读、设置页测试朗读
   ═══════════════════════════════════════════════ */

const NekoTTS = (() => {
  const CACHE_MAX = 16;
  const cache = new Map();          // key -> object URL（同一消息重复点击不重复计费）

  let audio = null;
  let activeBtn = null;
  let activeUrl = null;
  let activeTemporary = false;
  let requestSeq = 0;
  let abortCtrl = null;

  function enabled() {
    return AppState.settings.tts_enabled !== false;
  }

  function autoReadEnabled() {
    return enabled() && !!AppState.settings.tts_auto_read;
  }

  function setBtnState(btn, state) {
    if (!btn) return;
    btn.classList.remove('loading', 'playing');
    if (state === 'loading') {
      btn.classList.add('loading');
      btn.textContent = '⏳';
      btn.title = '正在合成语音...';
      btn.setAttribute('aria-label', '正在合成语音');
    } else if (state === 'playing') {
      btn.classList.add('playing');
      btn.textContent = '⏹';
      btn.title = '停止朗读';
      btn.setAttribute('aria-label', '停止朗读');
    } else {
      btn.textContent = '🔊';
      btn.title = '朗读这条消息';
      btn.setAttribute('aria-label', '朗读这条消息');
    }
  }

  // 合并 AppState.settings 和设置页测试时传入的临时表单值
  function resolveConfig(override) {
    const s = AppState.settings || {};
    const o = override || {};
    const pick = (key, fallback) => {
      if (o[key] !== undefined && o[key] !== null) return o[key];
      if (s[key] !== undefined && s[key] !== null) return s[key];
      return fallback;
    };
    return {
      voice: pick('tts_voice_id', 'stella') || 'stella',
      model: pick('tts_model', '') || '',
      baseUrl: pick('tts_base_url', '') || '',
      apiKey: pick('tts_api_key', '') || '',
      filterMarkdown: pick('tts_filter_markdown', true) !== false,
      chatBase: pick('base_url', '') || '',
      chatApiKey: pick('api_key', '') || ''
    };
  }

  function cacheKey(text, cfg) {
    return [cfg.voice, cfg.model, cfg.baseUrl, cfg.filterMarkdown ? '1' : '0', text].join('\u0001');
  }

  function cleanupActiveUrl() {
    if (activeTemporary && activeUrl) {
      try { URL.revokeObjectURL(activeUrl); } catch (e) { /* ignore */ }
    }
    activeUrl = null;
    activeTemporary = false;
  }

  function stop() {
    requestSeq++;
    if (abortCtrl) {
      try { abortCtrl.abort(); } catch (e) { /* ignore */ }
      abortCtrl = null;
    }
    if (audio) {
      try { audio.pause(); } catch (e) { /* ignore */ }
      audio.onended = null;
      audio.onerror = null;
      audio.src = '';
      audio = null;
    }
    if (activeBtn) setBtnState(activeBtn, 'idle');
    activeBtn = null;
    cleanupActiveUrl();
  }

  function remember(key, url) {
    cache.set(key, url);
    while (cache.size > CACHE_MAX) {
      const oldestKey = cache.keys().next().value;
      const oldUrl = cache.get(oldestKey);
      cache.delete(oldestKey);
      // 正在播放的地址先不释放
      if (oldUrl && oldUrl !== activeUrl) {
        try { URL.revokeObjectURL(oldUrl); } catch (e) { /* ignore */ }
      }
    }
  }

  async function fetchAudioUrl(text, override, useCache) {
    const cfg = resolveConfig(override);
    let key = null;
    if (useCache) {
      key = cacheKey(text, cfg);
      if (cache.has(key)) {
        return { url: cache.get(key), temporary: false };
      }
    }

    const payload = { text };
    if (override) {
      // 设置面板“测试朗读”：把当前表单里尚未保存的值也带上
      payload.voice_id = cfg.voice;
      payload.filter_markdown = cfg.filterMarkdown;
      payload.tts_model = cfg.model;
      payload.tts_base_url = cfg.baseUrl;
      payload.tts_api_key = cfg.apiKey;
      payload.api_key = cfg.chatApiKey;
      payload.chat_base_url = cfg.chatBase;
    }

    abortCtrl = new AbortController();
    const ctrl = abortCtrl;
    let resp;
    try {
      resp = await fetch('/api/tts', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
        signal: ctrl.signal
      });
    } finally {
      if (abortCtrl === ctrl) abortCtrl = null;
    }

    const ct = (resp.headers.get('content-type') || '').toLowerCase();
    if (!resp.ok) {
      let msg = `HTTP ${resp.status}`;
      if (ct.includes('application/json')) {
        const j = await resp.json().catch(() => null);
        if (j && j.error) msg = j.error;
      } else {
        const t = await resp.text().catch(() => '');
        if (t) msg = t.slice(0, 200);
      }
      throw new Error(msg);
    }

    if (ct.includes('application/json')) {
      const j = await resp.json().catch(() => null);
      throw new Error((j && j.error) || 'TTS 返回了错误数据');
    }

    const blob = await resp.blob();
    if (!blob || !blob.size) throw new Error('TTS 返回了空音频');
    const url = URL.createObjectURL(blob);
    if (useCache && key) remember(key, url);
    return { url, temporary: !(useCache && key) };
  }

  async function playUrl(url, temporary, btn, seq) {
    if (seq !== requestSeq) {
      if (temporary) {
        try { URL.revokeObjectURL(url); } catch (e) { /* ignore */ }
      }
      return;
    }
    activeUrl = url;
    activeTemporary = temporary;
    audio = new Audio(url);
    audio.onended = () => { if (seq === requestSeq) stop(); };
    audio.onerror = () => {
      if (seq !== requestSeq) return;
      stop();
      showToast('语音播放失败，请检查音频格式或重试', 'error');
    };
    setBtnState(btn, 'playing');

    try {
      await audio.play();
    } catch (err) {
      if (seq === requestSeq) {
        stop();
        throw new Error('浏览器未能播放音频，请再点一次朗读按钮');
      }
    }
  }

  async function speak(text, btn, override) {
    const clean = (text || '').trim();
    if (!enabled()) {
      showToast('请先在设置中开启语音朗读', 'error');
      return;
    }
    if (!clean) {
      showToast('这条消息没有可朗读的文字', 'error');
      return;
    }
    // 再次点击正在加载/播放的按钮 = 停止
    if (btn && btn === activeBtn) {
      stop();
      return;
    }

    stop();
    const seq = requestSeq;
    activeBtn = btn || null;
    setBtnState(activeBtn, 'loading');

    try {
      const { url, temporary } = await fetchAudioUrl(clean, override, !override);
      await playUrl(url, temporary, activeBtn, seq);
    } catch (err) {
      if (seq !== requestSeq) return;
      if (err && err.name === 'AbortError') return;
      stop();
      showToast('朗读失败: ' + (err.message || err), 'error');
    }
  }

  // 设置页“测试朗读”使用：临时配置、不写入缓存，返回后直接播放
  async function preview(text, override) {
    const clean = (text || '').trim();
    if (!clean) throw new Error('测试文本为空');
    stop();
    const seq = requestSeq;
    const { url, temporary } = await fetchAudioUrl(clean, override || {}, false);
    await playUrl(url, temporary, null, seq);
  }

  function autoSpeak(text, btn) {
    if (!autoReadEnabled()) return;
    speak(text, btn);
  }

  // 事件委托：点击任意 AI 消息下方的 🔊 按钮
  document.addEventListener('click', (e) => {
    const btn = e.target && e.target.closest ? e.target.closest('.tts-btn') : null;
    if (!btn) return;
    e.preventDefault();
    e.stopPropagation();
    const row = btn.closest('.message-row');
    const bubble = row ? row.querySelector('.msg-bubble') : null;
    if (!bubble) return;
    speak(bubble.textContent || '', btn);
  });

  // 切到后台时停止播放，避免声音一直响
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) stop();
  });

  return { speak, autoSpeak, preview, stop, isEnabled: enabled };
})();
