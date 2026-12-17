/* ═══════════════════════════════════════════════
   NekoChat — chat.js: 聊天核心 + SSE 流式处理
   ═══════════════════════════════════════════════ */

let _storyBubbleId = 0;  // unique ID for story bubbles

// 故事元信息以 AppState.chats 为准：在设置里改完背景后，正在开着的对话立即用新值
function getStoryMeta(chatId) {
  const chat = AppState.chats.find(c => c.chat_id === chatId) || null;
  const tgt = AppState.activeChat.target || {};
  const pick = (key, fallbackKey) => {
    if (chat && chat[key] !== undefined && chat[key] !== null) return chat[key];
    return tgt[fallbackKey] !== undefined && tgt[fallbackKey] !== null ? tgt[fallbackKey] : '';
  };
  let chars = [];
  if (chat && Array.isArray(chat.story_chars) && chat.story_chars.length) {
    chars = chat.story_chars
      .map(sc => AppState.characters.find(c => c.id === sc.id))
      .filter(Boolean);
  }
  if (!chars.length) {
    chars = Array.isArray(tgt._storyChars) && tgt._storyChars.length
      ? tgt._storyChars
      : AppState.characters;
  }
  return {
    background: pick('story_background', '_storyBackground'),
    style: pick('narrative_style', '_narrativeStyle'),
    title: pick('title', '_storyTitle'),
    chatBg: pick('chat_background', '_storyBg'),
    avatar: pick('story_avatar', '_storyAvatar'),
    chars
  };
}

const inputEl = document.getElementById('message-input');
const sendBtn = document.getElementById('btn-send');
const atBtn = document.getElementById('btn-at-mention');
const imageBtn = document.getElementById('btn-image');
const imageFileInput = document.getElementById('image-file-input');
const pendingImagesBar = document.getElementById('pending-images');
const pendingImagesText = document.getElementById('pending-images-text');
const pendingImagesThumbs = document.getElementById('pending-images-thumbs');

// ── Image attachments ───────────────────────────
function getPendingImages() {
  const ac = AppState.activeChat;
  if (!ac) return [];
  if (!ac.pendingImages) ac.pendingImages = [];
  return ac.pendingImages;
}

function fileToDataUrl(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result);
    reader.onerror = reject;
    reader.readAsDataURL(file);
  });
}

function renderPendingImages() {
  const imgs = getPendingImages();
  if (imgs.length === 0) {
    pendingImagesBar.classList.add('hidden');
    pendingImagesThumbs.innerHTML = '';
    pendingImagesText.textContent = '';
    return;
  }
  pendingImagesBar.classList.remove('hidden');
  pendingImagesText.textContent = `已选择 ${imgs.length} 张图片`;
  pendingImagesThumbs.innerHTML = imgs.map((im, i) =>
    `<img src="${im.url}" class="pending-thumb" data-idx="${i}" title="点击移除">`).join('');
  pendingImagesThumbs.querySelectorAll('.pending-thumb').forEach(el => {
    el.addEventListener('click', () => {
      imgs.splice(parseInt(el.dataset.idx, 10), 1);
      renderPendingImages();
    });
  });
}

imageBtn.addEventListener('click', () => imageFileInput.click());
imageFileInput.addEventListener('change', async (e) => {
  const files = [...e.target.files];
  for (const f of files) {
    if (!f.type.startsWith('image/')) continue;
    try {
      getPendingImages().push({ name: f.name, url: await fileToDataUrl(f) });
    } catch (err) { /* skip unreadable file */ }
  }
  renderPendingImages();
  e.target.value = '';
});
document.getElementById('btn-clear-images').addEventListener('click', () => {
  AppState.activeChat.pendingImages = [];
  renderPendingImages();
});

// 把本地消息数组转成发往 API 的 messages：
// 最后一条带图片的用多模态 content 数组，历史只保留文本(附[图片]标记)，避免每轮重发 base64
function buildApiMessages(msgs, withImagesForLast) {
  return msgs.map((m, i) => {
    const imgs = m.images || [];
    const isLast = i === msgs.length - 1;
    if (imgs.length && isLast && withImagesForLast) {
      const parts = [];
      if (m.content) parts.push({ type: 'text', text: m.content });
      imgs.forEach(u => parts.push({ type: 'image_url', image_url: { url: u } }));
      return { role: m.role, content: parts };
    }
    const text = m.content || '';
    return { role: m.role, content: imgs.length ? `${text} [图片]` : text };
  });
}

// ── Send Message ────────────────────────────────
inputEl.addEventListener('keydown', async (e) => {
  if (e.key === 'Enter' && !e.shiftKey) {
    e.preventDefault();
    await sendMessage();
  }
  // Auto-resize
  inputEl.style.height = 'auto';
  inputEl.style.height = Math.min(inputEl.scrollHeight, 120) + 'px';
});

sendBtn.addEventListener('click', sendMessage);

async function sendMessage() {
  const message = inputEl.value.trim();
  const images = getPendingImages().map(im => im.url);

  const ac = AppState.activeChat;
  const meta = getStoryMeta(ac.chat_id);
  if (!ac.target) {
    showToast('请先选择一个对话nya~', 'error');
    return;
  }
  if (!message && images.length === 0) return;
  if (!AppState.settings.api_key) {
    openSettings();
    showToast('请先设置API Key nya~', 'error');
    return;
  }

  // Clear input + selected images
  inputEl.value = '';
  inputEl.style.height = 'auto';
  ac.pendingImages = [];
  renderPendingImages();
  sendBtn.disabled = true;

  // Hide welcome
  document.getElementById('welcome-screen').classList.add('hidden');

  // Add user message to DOM
  addMessageToDom('user', message, null, false, images);
  // Sync to state array
  ac.messages.push({ role: 'user', content: message, images: images.length ? images : undefined });

  // Create new chat if needed
  if (!ac.chat_id) {
    const ts = new Date().toISOString().replace(/[:.]/g, '-').substring(0, 19);
    if (ac.type === 'group') {
      ac.chat_id = `group_${ac.target.id}`;
    } else if (ac.type === 'story') {
      ac.chat_id = `story_${ac.target.id}_${Date.now()}`;
    } else {
      ac.chat_id = `private_${ac.target.id}`;
    }
    updateChatHeader();
  }

  if (ac.type === 'group') {
    await sendGroupMessage(message);
  } else if (ac.type === 'story') {
    await sendStoryMessage(message);
  } else {
    await sendPrivateMessage(message);
  }

  sendBtn.disabled = false;
  inputEl.focus();
}

// ── Diary context injection ───────────────────
async function injectDiaryContext(charIds) {
  if (!charIds || charIds.length === 0) return [];
  const injected = [];
  for (const cid of charIds) {
    try {
      const resp = await fetch(`/api/diaries/visible/${cid}`);
      if (!resp.ok) continue;
      const diaries = await resp.json();
      for (const d of diaries) {
        injected.push({
          role: 'user',
          content: `【📔 ${d.owner_name}的日记 (${d.date})\n以下是${d.owner_name}写的一篇日记：】\n${d.content}`
        });
      }
    } catch {}
  }
  return injected;
}

// ── Private Chat / Story SSE ────────────────────
async function sendPrivateMessage(message) {
  const ac = AppState.activeChat;
  const isStory = ac.mode === 'story';
  const meta = getStoryMeta(ac.chat_id);  // 故事元信息（私聊下为空，用于统一取 title/background）

  // Create streaming bubble
  const { row: streamRow, contentEl: streamContent } = createStreamingBubble(null, 'main');
  streamContent.innerHTML = '<span class="typing-dot"></span><span class="typing-dot"></span><span class="typing-dot"></span>';

  // Build context messages (current user msg is already in ac.messages)
  const ctxN = AppState.settings.context_private ?? 500;
  const contextMessages = buildApiMessages(ac.messages.slice(-ctxN), true);

  // 可见日记单独传递（不计入上下文条数，由后端放到最前）
  const diaryMsgs = await injectDiaryContext([ac.target.id]);

  try {
    const resp = await fetch('/api/chat/private', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        character_id: ac.target.id,
        chat_id: ac.chat_id,
        mode: ac.mode,
        messages: contextMessages,
        diary_context: diaryMsgs,
        api_key: AppState.settings.api_key,
        base_url: AppState.settings.base_url,
        model: AppState.settings.model,
        api_format: AppState.settings.api_format || 'openai',
        encoding_input: AppState.settings.encoding_input || 'none',
        encoding_output: AppState.settings.encoding_output || 'none',
        encoding_retry_max: AppState.settings.encoding_retry_max ?? 2,
        story_background: meta.background,
        narrative_style: meta.style,
        title: meta.title,
        temperature: ac.target.temperature || 0.9
      })
    });

    if (!resp.ok) {
      const err = await resp.json().catch(() => ({ error: '请求失败' }));
      streamContent.innerHTML = `<span style="color:var(--error)">${err.error || '请求失败，请检查API设置nya~'}</span>`;
      return;
    }

    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    let fullResponse = '';
    let decodeError = '';
    let decodeRetries = 0;
    let retrySuccess = false;

    while (true) {
      const { done, value } = await reader.read();
      if (done) break;

      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.split('\n');
      buffer = lines.pop();

      for (const line of lines) {
        if (line.startsWith('data: ')) {
          const dataStr = line.slice(6);
          if (dataStr.trim() === '[DONE]') continue;
          try {
            const data = JSON.parse(dataStr);
            if (data.error) {
              streamContent.innerHTML = `<span style="color:var(--error)">${data.error}</span>`;
              // 必须取消读取，否则 SSE 连接不释放，连接池占满后后续请求会卡住
              // 释放 SSE 连接（不 await：流未关闭时 cancel 可能长时间不 settle，不能卡住发送流程）
              try { reader.cancel().catch(() => {}); } catch (e) {}
              return;
            }
            if (data.decode_error) decodeError = data.decode_error;
            if (data.decode_retries != null) decodeRetries = data.decode_retries;
            if (data.decode_retry_success) retrySuccess = true;
            if (data.delta) {
              fullResponse += data.delta;
              streamContent.textContent = fullResponse;
              scrollToBottom();
            }
          } catch (e) { /* skip partial chunks */ }
        }
      }
    }

    if (decodeError) {
      showToast(`回复解码失败，已自动重连 ${decodeRetries} 次仍失败`, 'error');
    } else if (retrySuccess) {
      showToast(`回复解码失败，自动重连 ${decodeRetries} 次后成功 ♻️`);
    }

    // Update time
    const now = new Date();
    const time = `${String(now.getHours()).padStart(2,'0')}:${String(now.getMinutes()).padStart(2,'0')}:${String(now.getSeconds()).padStart(2,'0')}`;
    streamRow.querySelector('.msg-time').textContent = time;

    // Sync AI response to state
    ac.messages.push({ role: 'assistant', content: fullResponse || '(空回复)' });

    // Remove typing dots if empty
    if (!fullResponse) {
      streamContent.innerHTML = '<span style="color:var(--text-secondary)">(空回复)</span>';
    }

    // 自动朗读（设置中开启时才生效）
    if (fullResponse && typeof NekoTTS !== 'undefined') {
      NekoTTS.autoSpeak(fullResponse, streamRow.querySelector('.tts-btn'));
    }

    // Refresh chat list
    refreshChatList();

    // Auto diary check (delayed to let SSE stream cleanup)
    setTimeout(async () => {
      try {
        const resp = await fetch('/api/diaries/tick/' + ac.chat_id, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            messages: ac.messages.slice(-(AppState.settings.context_diary ?? 500)),
            api_key: AppState.settings.api_key,
            base_url: AppState.settings.base_url,
            model: AppState.settings.model,
            api_format: AppState.settings.api_format || 'openai',
            character_name: ac.target?.name || 'AI'
          })
        });
        const data = await resp.json();
        if (data.generated) {
          showToast('📔 自动生成了一篇新日记！点📔查看');
        }
      } catch {}
    }, 100);

  } catch (err) {
    streamContent.innerHTML = `<span style="color:var(--error)">网络错误: ${err.message}</span>`;
  }
}

// ── Group Chat SSE (multi-character) ────────────
async function sendGroupMessage(message) {
  const ac = AppState.activeChat;
  const group = ac.target;

  // Determine responders (will be handled by backend @ detection)
  const ctxN = AppState.settings.context_group ?? 500;
  const history = ac.messages.slice(-ctxN);

  // 可见日记单独传递（不计入上下文条数，由后端放到最前）
  const diaryMsgs = await injectDiaryContext(group.members || []);

  // Create streaming bubbles for each potential responder
  const memberIds = group.members || [];
  const streamingRows = {};

  try {
    const resp = await fetch('/api/chat/group', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        group_id: group.id,
        chat_id: ac.chat_id,
        message: message,
        chat_history: history,
        images: (ac.messages[ac.messages.length - 1]?.images) || [],
        diary_context: diaryMsgs,
        api_key: AppState.settings.api_key,
        base_url: AppState.settings.base_url,
        model: AppState.settings.model,
        api_format: AppState.settings.api_format || 'openai',
        encoding_input: AppState.settings.encoding_input || 'none',
        encoding_output: AppState.settings.encoding_output || 'none',
        encoding_retry_max: AppState.settings.encoding_retry_max ?? 2
      })
    });

    if (!resp.ok) {
      const err = await resp.json().catch(() => ({ error: '请求失败' }));
      addMessageToDom('assistant', `群聊请求失败: ${err.error || '未知错误'}`, null, false);
      return;
    }

    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    const responses = {};   // reply_index -> { cid, name, text }
    const replyOrder = [];  // 按出现顺序记录 reply_index

    while (true) {
      const { done, value } = await reader.read();
      if (done) break;

      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.split('\n');
      buffer = lines.pop();

      for (const line of lines) {
        if (line.startsWith('data: ')) {
          const dataStr = line.slice(6);
          if (dataStr.trim() === '[DONE]') continue;
          try {
            const data = JSON.parse(dataStr);
            if (data.encoding_retry_success) {
              showToast(`回复解码失败，自动重连 ${data.decode_retries || 0} 次后成功 ♻️`);
              continue;
            }
            if (data.error) {
              const char = AppState.characters.find(c => c.id === data.character_id);
              const retryInfo = data.decode_retries ? `（已自动重连 ${data.decode_retries} 次）` : '';
              addMessageToDom('assistant', `[${char?.name || 'AI'}] 错误: ${data.error}${retryInfo}`, char?.name, false);
              continue;
            }
            if (data.delta && data.character_id) {
              // 用后端给的 reply_index 分气泡：同一角色一轮多次回复也各占一条
              const rid = (data.reply_index != null) ? data.reply_index : data.character_id;
              if (!streamingRows[rid]) {
                const char = AppState.characters.find(c => c.id === data.character_id);
                const nm = char?.name || data.character_name || data.character_id;
                const result = createStreamingBubble(nm, data.character_id);
                streamingRows[rid] = { row: result.row, contentEl: result.contentEl };
                result.contentEl.textContent = '';
                responses[rid] = { cid: data.character_id, name: nm, text: '' };
                replyOrder.push(rid);
              }
              responses[rid].text += data.delta;
              const sr = streamingRows[rid];
              if (sr && sr.contentEl) sr.contentEl.textContent = responses[rid].text;
              scrollToBottom();
            }
          } catch (e) { /* skip */ }
        }
      }
    }

    // Update times
    const now = new Date();
    const time = `${String(now.getHours()).padStart(2,'0')}:${String(now.getMinutes()).padStart(2,'0')}:${String(now.getSeconds()).padStart(2,'0')}`;
    Object.keys(streamingRows).forEach(cid => {
      const sr = streamingRows[cid];
      if (sr && sr.row) sr.row.querySelector('.msg-time').textContent = time;
    });

    // Sync all group responses to state（按 reply_index 逐条 push，不再按角色合并）
    replyOrder.forEach(rid => {
      const r = responses[rid];
      ac.messages.push({
        role: 'assistant',
        content: r.text || '(空回复)',
        character_name: r.name,
        character_id: r.cid
      });
    });

    // 自动朗读：群聊可能一次返回多条，这里朗读最后一条回复
    if (replyOrder.length && typeof NekoTTS !== 'undefined') {
      const lastRid = replyOrder[replyOrder.length - 1];
      const lastReply = responses[lastRid];
      const lastRow = streamingRows[lastRid] && streamingRows[lastRid].row;
      if (lastReply && lastReply.text) {
        NekoTTS.autoSpeak(lastReply.text, lastRow ? lastRow.querySelector('.tts-btn') : null);
      }
    }

    // Auto diary check (delayed to let SSE stream cleanup)
    if (typeof checkDiaryAutoGenerate === 'function') {
      setTimeout(() => checkDiaryAutoGenerate(ac.chat_id, ac.messages), 100);
    }

    refreshChatList();

  } catch (err) {
    addMessageToDom('assistant', `网络错误: ${err.message}`, null, false);
  }
}

// ── Story Chat (multi-character, single bubble) ──
async function sendStoryMessage(message) {
  const ac = AppState.activeChat;
  const meta = getStoryMeta(ac.chat_id);
  let chars = meta.chars || [];
  const bg = meta.background || '';
  const style = meta.style || '自然流畅';

  if (chars.length === 0) {
    // Fallback: use all available characters instead of crashing
    chars = AppState.characters;
    if (chars.length === 0) {
      showToast('没有可用角色nya~', 'error');
      sendBtn.disabled = false; inputEl.focus();
      return;
    }
  }

  // Build combined system prompt for all characters
  const charDescriptions = chars.map(c =>
    `【${c.name}】${c.system_prompt}`
  ).join('\n');
  
  const systemPrompt = `你是一个故事叙述AI。参考以下角色的性格设定来驱动叙事，用统一的叙述者视角回复一个完整的场景。

【参考角色】
${charDescriptions}

【故事设定】${bg}
【叙事风格】${style}

在回复中自然地轮流展现角色的对话和动作，像写小说一样顺畅推进剧情。不需要固定格式，整体为叙事段落。`;

  const ctxN = AppState.settings.context_private ?? 500;
  const contextMessages = buildApiMessages(ac.messages.slice(-ctxN), true);

  // 可见日记单独传递（不计入上下文条数，由后端放到最前）
  const storyDiaryMsgs = await injectDiaryContext(chars.map(c => c.id));

  // Combined avatar + name display
  const avatarsHtml = chars.map(c => getCharAvatar(c)).join('');
  const namesStr = chars.map(c => c.name).join('、');
  const storyId = `story-content-${++_storyBubbleId}`;

  // Create ONE streaming bubble with combined header
  const container = document.getElementById('messages-list');
  const row = document.createElement('div');
  row.className = 'message-row';
  
  const avatarDiv = document.createElement('div');
  avatarDiv.className = 'msg-avatar-group';
  avatarDiv.innerHTML = avatarsHtml;
  
  const bodyDiv = document.createElement('div');
  bodyDiv.className = 'msg-body';
  bodyDiv.innerHTML = `
    <div class="msg-sender">${namesStr}</div>
    <div class="msg-bubble bubble-story" id="${storyId}"></div>
    <div class="msg-footer">
      <span class="msg-time"></span>
      ${ttsButtonHtml()}
    </div>
  `;
  
  row.appendChild(avatarDiv);
  row.appendChild(bodyDiv);
  container.appendChild(row);
  scrollToBottom();

  const storyContent = document.getElementById(storyId);
  storyContent.innerHTML = '<span class="typing-dot"></span><span class="typing-dot"></span><span class="typing-dot"></span>';

  try {
    const resp = await fetch('/api/chat/private', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        character_id: chars[0].id, chat_id: ac.chat_id, mode: 'story',
        messages: contextMessages,
        diary_context: storyDiaryMsgs,
        api_key: AppState.settings.api_key,
        base_url: AppState.settings.base_url, model: AppState.settings.model,
        api_format: AppState.settings.api_format || 'openai',
        encoding_input: AppState.settings.encoding_input || 'none',
        encoding_output: AppState.settings.encoding_output || 'none',
        encoding_retry_max: AppState.settings.encoding_retry_max ?? 2,
        temperature: 0.9,
        story_background: bg, narrative_style: style,
        title: meta.title || '', chat_background: meta.chatBg || '',
        story_avatar: meta.avatar || '',
        story_chars: chars.map(c => ({ id: c.id, name: c.name })),
        _system_override: systemPrompt
      })
    });

    if (!resp.ok) {
      const err = await resp.json().catch(() => ({ error: '请求失败' }));
      storyContent.innerHTML = `<span style="color:var(--error)">${err.error}</span>`;
      return;
    }

    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '', fullResponse = '', streamError = '', decodeRetries = 0, retrySuccess = false;

    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.split('\n');
      buffer = lines.pop();
      for (const line of lines) {
        if (line.startsWith('data: ') && !line.includes('[DONE]')) {
          try {
            const d = JSON.parse(line.slice(6));
            if (d.error) { streamError = String(d.error); break; }
            if (d.decode_retries != null) decodeRetries = d.decode_retries;
            if (d.decode_retry_success) retrySuccess = true;
            if (d.delta) { fullResponse += d.delta; storyContent.textContent = fullResponse; scrollToBottom(); }
          } catch (e) {}
        }
      }
      if (streamError) break;
    }

    // 上游出错：把原文显示在气泡里，不写进历史（不要显示成"(空回复)"）
    if (streamError) {
      try { reader.cancel().catch(() => {}); } catch (e) {}   // 释放连接（不 await，避免卡住）
      storyContent.textContent = '生成失败：' + streamError;
      storyContent.style.color = 'var(--error)';
      row.querySelector('.msg-time').textContent = new Date().toLocaleTimeString('zh-CN', { hour12: false });
      refreshChatList();
      return;
    }

    if (retrySuccess) {
      showToast(`回复解码失败，自动重连 ${decodeRetries} 次后成功 ♻️`);
    }

    const now = new Date();
    row.querySelector('.msg-time').textContent =
      `${String(now.getHours()).padStart(2,'0')}:${String(now.getMinutes()).padStart(2,'0')}:${String(now.getSeconds()).padStart(2,'0')}`;
    if (!fullResponse) storyContent.innerHTML = '<span style="color:var(--text-secondary)">(空回复)</span>';

    ac.messages.push({
      role: 'assistant',
      content: fullResponse || '(空回复)',
      character_name: namesStr
    });

    // 自动朗读（设置中开启时才生效）
    if (fullResponse && typeof NekoTTS !== 'undefined') {
      NekoTTS.autoSpeak(fullResponse, row.querySelector('.tts-btn'));
    }

    // Auto diary check (delayed to let SSE stream cleanup)
    if (typeof checkDiaryAutoGenerate === 'function') {
      setTimeout(() => checkDiaryAutoGenerate(ac.chat_id, ac.messages), 100);
    }

  } catch (err) {
    storyContent.innerHTML = `<span style="color:var(--error)">${err.message}</span>`;
  }

  refreshChatList();
}

// ── Build story prompt helper ───────────────────
function buildStoryPrompt(char, background, style) {
  return `你是${char.name}，${char.system_prompt}

【重要：叙事模式】
你正在参与一个互动故事。请用小说叙事的方式回复，包括：
- 环境描写：场景、氛围、光线、声音等
- 动作描写：角色的肢体动作、表情变化、细节行为
- 心理描写：角色的内心感受和情绪变化
- 对话描写：自然地融入对话，但对话只是叙事的一部分

【背景故事】
${background}

【叙事风格】
${style}

请注意：
- 每次回复控制在2-4段
- 对话和叙事自然地交织在一起
- 保持角色个性，不要OOC
- 用户输入的是"故事中发生的事"，请据此推进剧情`;
}

async function refreshChatList() {
  try {
    AppState.chats = await apiGet('/api/chats');
    renderChatList();
  } catch (e) { /* ignore */ }
}

// ── @mention for group chat ────────────────────
let mentionPopover = null;

// ── Undo last round ─────────────────────────────
document.getElementById('btn-undo').addEventListener('click', undoLastRound);

async function undoLastRound() {
  const ac = AppState.activeChat;
  if (!ac.chat_id) { showToast('没有活跃对话', 'error'); return; }

  try {
    const url = `/api/chats/${ac.chat_id}/undo`;
    const resp = await fetch(url, { method: 'POST' });
    
    let data;
    try {
      data = await resp.json();
    } catch {
      // Not JSON — probably HTML error page
      const text = await resp.text().catch(() => '');
      showToast(`撤销失败: 服务器返回非JSON (${resp.status}) ${text.substring(0,100)}`, 'error');
      return;
    }

    if (data.status !== 'ok') {
      showToast(`撤销失败: ${data.error || '未知错误'} (${resp.status})`, 'error');
      return;
    }

    // Reload from server
    await loadMessages(0);
    
    if (ac.messages.length === 0) {
      document.getElementById('welcome-screen').classList.remove('hidden');
      AppState.activeChat.chat_id = null;
    }
    
    refreshChatList();
    showToast(`已撤销 ${data.removed || ''} 条消息 ↩️`);
  } catch (e) {
    showToast('撤销失败', 'error');
  }
}

atBtn.addEventListener('click', () => {
  showMentionPopover();
});

inputEl.addEventListener('input', () => {
  const val = inputEl.value;
  const cursorPos = inputEl.selectionStart;
  const textBeforeCursor = val.substring(0, cursorPos);
  const atMatch = textBeforeCursor.match(/@([^\s@]*)$/);

  if (atMatch) {
    showMentionPopover(atMatch[1]);
  } else {
    hideMentionPopover();
  }
});

function showMentionPopover(filter = '') {
  const ac = AppState.activeChat;
  if (ac.type !== 'group' || !ac.target) return;

  const members = (ac.target.members || [])
    .map(cid => AppState.characters.find(c => c.id === cid))
    .filter(Boolean);

  const filtered = filter
    ? members.filter(c => c.name.toLowerCase().includes(filter.toLowerCase()))
    : members;

  if (filtered.length === 0) { hideMentionPopover(); return; }

  if (!mentionPopover) {
    mentionPopover = document.createElement('div');
    mentionPopover.className = 'mention-popover';
    document.getElementById('input-area').appendChild(mentionPopover);
  }

  mentionPopover.innerHTML = filtered.map(c => `
    <div class="mention-item" data-char-name="${c.name}">
      <span class="mention-avatar">${getCharAvatar(c)}</span>
      <span>${escapeHtml(c.name)}</span>
    </div>
  `).join('');

  mentionPopover.style.display = 'block';

  mentionPopover.querySelectorAll('.mention-item').forEach(item => {
    item.addEventListener('click', () => {
      const name = item.dataset.charName;
      const val = inputEl.value;
      const cursorPos = inputEl.selectionStart;
      const textBeforeCursor = val.substring(0, cursorPos);
      const atIndex = textBeforeCursor.lastIndexOf('@');
      const newVal = val.substring(0, atIndex) + `@${name} ` + val.substring(cursorPos);
      inputEl.value = newVal;
      const newPos = atIndex + name.length + 2;
      inputEl.setSelectionRange(newPos, newPos);
      inputEl.focus();
      hideMentionPopover();
    });
  });
}

function hideMentionPopover() {
  if (mentionPopover) mentionPopover.style.display = 'none';
}

document.addEventListener('click', (e) => {
  if (mentionPopover && !mentionPopover.contains(e.target) && e.target !== inputEl && e.target !== atBtn) {
    hideMentionPopover();
  }
});
