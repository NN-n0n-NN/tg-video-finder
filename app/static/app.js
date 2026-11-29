(() => {
  const state = {
    mode: 'hybrid',
    currentUserId: null,
    scanPoller: null,
    lastConfig: null,
    cloudMode: false,
    tgInitData: '',
    deferredInstallPrompt: null,
  };

  // Detect Telegram Mini App (Android / iPhone / iPad native WebApp container)
  const tgWebApp = (window.Telegram && window.Telegram.WebApp) ? window.Telegram.WebApp : null;
  if (tgWebApp && tgWebApp.initData) {
    state.tgInitData = tgWebApp.initData;
    try {
      tgWebApp.ready();
      tgWebApp.expand();
    } catch {}
  }

  // Capture Android Chrome PWA Install Prompt
  window.addEventListener('beforeinstallprompt', (e) => {
    e.preventDefault();
    state.deferredInstallPrompt = e;
    const btn = document.getElementById('androidInstallBtn');
    if (btn) btn.classList.remove('hidden');
  });

  const $ = (id) => document.getElementById(id);

  function showToast(msg, ms = 2600) {
    const el = $('toast');
    el.textContent = msg;
    el.classList.remove('hidden');
    clearTimeout(el._timer);
    el._timer = setTimeout(() => el.classList.add('hidden'), ms);
  }

  async function api(url, options = {}) {
    const extraHeaders = {};
    if (state.tgInitData) {
      extraHeaders['X-TG-Init-Data'] = state.tgInitData;
    }
    const resp = await fetch(url, {
      headers: { 'Content-Type': 'application/json', ...extraHeaders, ...(options.headers || {}) },
      ...options,
    });
    const text = await resp.text();
    let data = {};
    try { data = text ? JSON.parse(text) : {}; } catch { data = { detail: text }; }
    if (resp.status === 401 && data.detail === 'REMOTE_AUTH_REQUIRED') {
      showAuthGate();
      throw new Error('需要远程访问口令解锁');
    }
    if (!resp.ok) {
      throw new Error(data.detail || `请求失败 (${resp.status})`);
    }
    return data;
  }

  function showAuthGate(errText = '') {
    $('authOverlay').classList.remove('hidden');
    const errEl = $('authErrorMsg');
    if (errText) {
      errEl.textContent = errText;
      errEl.classList.remove('hidden');
    } else {
      errEl.classList.add('hidden');
    }
  }

  function hideAuthGate() {
    $('authOverlay').classList.add('hidden');
  }

  $('authLoginForm').addEventListener('submit', async (e) => {
    e.preventDefault();
    const passcode = $('authPasscodeInput').value.trim();
    if (!passcode) return;
    try {
      await api('/api/auth/login', {
        method: 'POST',
        body: JSON.stringify({ passcode }),
      });
      $('authPasscodeInput').value = '';
      hideAuthGate();
      showToast('解锁成功！30 天内免重输');
      bootstrapData();
    } catch (err) {
      const errEl = $('authErrorMsg');
      errEl.textContent = `❌ ${err.message}`;
      errEl.classList.remove('hidden');
    }
  });

  function escapeHtml(s) {
    return (s || '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  function highlightText(text, terms) {
    let safe = escapeHtml(text || '');
    if (!terms || !terms.length) return safe;
    const unique = [...new Set(terms.filter((t) => t && t.length >= 1))].sort((a, b) => b.length - a.length);
    for (const term of unique.slice(0, 6)) {
      const escaped = term.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
      safe = safe.replace(new RegExp(`(${escaped})`, 'gi'), '<mark>$1</mark>');
    }
    return safe;
  }

  function formatDuration(sec) {
    if (sec === null || sec === undefined) return '';
    const m = Math.floor(sec / 60);
    const s = sec % 60;
    const h = Math.floor(m / 60);
    const mm = m % 60;
    return h > 0
      ? `${h}:${String(mm).padStart(2, '0')}:${String(s).padStart(2, '0')}`
      : `${mm}:${String(s).padStart(2, '0')}`;
  }

  function formatSize(bytes) {
    if (!bytes) return '';
    const mb = bytes / (1024 * 1024);
    return mb >= 1024 ? `${(mb / 1024).toFixed(2)} GB` : `${mb.toFixed(1)} MB`;
  }

  function formatRes(w, h) {
    if (!w && !h) return '';
    const edge = w && h ? Math.min(w, h) : (h || w);
    if (edge >= 2100) return '4K';
    if (edge >= 1400) return '2K';
    if (edge >= 1000) return '1080p';
    if (edge >= 700) return '720p';
    if (edge >= 460) return '480p';
    return `${edge}p`;
  }

  function formatDate(iso) {
    if (!iso) return '';
    try {
      const d = new Date(iso);
      return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
    } catch { return ''; }
  }

  function sourceLabel(src) {
    const map = {
      local: '本地索引',
      web_channel: '公开镜像',
      mtproto_channel: 'TG公开频道',
      mtproto_posts: 'TG全网标签',
      mtproto_global: 'TG已加群组',
    };
    return map[src] || src;
  }

  // --- Navigation Tabs ---
  function switchTab(tab) {
    document.querySelectorAll('.nav-btn').forEach((b) => b.classList.toggle('active', b.dataset.tab === tab));
    document.querySelectorAll('.view').forEach((v) => v.classList.toggle('active', v.id === `view-${tab}`));
    if (tab === 'channels') loadChannels();
    if (tab === 'settings') loadSettings();
  }

  document.querySelectorAll('.nav-btn').forEach((btn) => {
    btn.addEventListener('click', () => switchTab(btn.dataset.tab));
  });

  // --- Search Controls ---
  const searchInput = $('searchInput');
  const clearInputBtn = $('clearInputBtn');
  searchInput.addEventListener('input', () => {
    clearInputBtn.classList.toggle('hidden', !searchInput.value);
  });
  clearInputBtn.addEventListener('click', () => {
    searchInput.value = '';
    clearInputBtn.classList.add('hidden');
    searchInput.focus();
  });

  document.querySelectorAll('#modePills .pill').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.mode = btn.dataset.mode;
      document.querySelectorAll('#modePills .pill').forEach((b) => b.classList.toggle('active', b === btn));
    });
  });

  $('toggleFilterBtn').addEventListener('click', () => {
    $('filterDrawer').classList.toggle('hidden');
  });

  function readFilters() {
    const num = (id) => {
      const v = $(id).value.trim();
      return v === '' ? null : Number(v);
    };
    const flt = {
      min_resolution: num('fResolution'),
      days_ago: num('fDaysAgo'),
      sort_by: $('fSortBy').value || 'score',
      channel: $('fChannel').value.trim() || null,
      min_duration: num('fMinDur'),
      max_duration: num('fMaxDur'),
      min_size_mb: num('fMinSize'),
      max_size_mb: num('fMaxSize'),
      include_unknown_meta: $('fIncludeUnknown').checked,
    };
    let activeCount = 0;
    ['min_resolution', 'days_ago', 'channel', 'min_duration', 'max_duration', 'min_size_mb', 'max_size_mb'].forEach((k) => {
      if (flt[k] !== null && flt[k] !== '') activeCount++;
    });
    if (flt.sort_by !== 'score') activeCount++;
    const badge = $('filterCountBadge');
    badge.textContent = String(activeCount);
    badge.classList.toggle('hidden', activeCount === 0);
    return flt;
  }

  $('resetFilterBtn').addEventListener('click', () => {
    ['fResolution', 'fDaysAgo', 'fChannel', 'fMinDur', 'fMaxDur', 'fMinSize', 'fMaxSize'].forEach((id) => ($(id).value = ''));
    $('fSortBy').value = 'score';
    $('fIncludeUnknown').checked = true;
    readFilters();
  });

  async function runSearch(queryOverride = null) {
    const q = queryOverride !== null ? queryOverride : searchInput.value.trim();
    if (queryOverride !== null) {
      searchInput.value = q;
      clearInputBtn.classList.toggle('hidden', !q);
    }

    const filters = readFilters();
    $('loadingState').classList.remove('hidden');
    $('emptyState').classList.add('hidden');
    $('resultsGrid').innerHTML = '';
    $('searchMeta').classList.add('hidden');
    $('searchWarnings').classList.add('hidden');

    try {
      const res = await api('/api/search', {
        method: 'POST',
        body: JSON.stringify({ query: q, mode: state.mode, limit: 80, filters }),
      });
      renderSearchResult(res);
      loadHeaderStats();
      loadHistory();
    } catch (err) {
      showToast(`搜索出错：${err.message}`, 3500);
    } finally {
      $('loadingState').classList.add('hidden');
    }
  }

  function renderSearchResult(res) {
    const metaEl = $('searchMeta');
    const parts = [
      `<span>找到 <strong>${res.total_returned}</strong> 条公开视频（共候选 ${res.total_candidates} 条 · ${res.elapsed_ms}ms）</span>`,
    ];
    if (res.expanded_terms && res.expanded_terms.length > 1) {
      parts.push(`<span class="meta-tag">扩词：${escapeHtml(res.expanded_terms.slice(0, 4).join(' / '))}</span>`);
    }
    if (res.discovered_channels && res.discovered_channels.length) {
      parts.push(`<span class="meta-tag">新发现频道：${res.discovered_channels.map((c) => '@' + escapeHtml(c)).join(', ')}</span>`);
    }
    for (const s of res.sources || []) {
      parts.push(`<span class="meta-tag">${escapeHtml(s.name)} ${s.count}</span>`);
    }
    metaEl.innerHTML = parts.join('');
    metaEl.classList.remove('hidden');

    const warnEl = $('searchWarnings');
    if (res.warnings && res.warnings.length) {
      warnEl.innerHTML = res.warnings.map((w) => `<div>⚠️ ${escapeHtml(w)}</div>`).join('');
      warnEl.classList.remove('hidden');
    }

    const grid = $('resultsGrid');
    if (!res.items || !res.items.length) {
      $('emptyState').classList.remove('hidden');
      return;
    }

    grid.innerHTML = res.items.map((v) => {
      const dur = formatDuration(v.duration_sec);
      const resLbl = formatRes(v.width, v.height);
      const sz = formatSize(v.file_size);
      const dateStr = formatDate(v.published_at);
      const titleText = v.caption || v.file_name || `公开视频 #${v.message_id}`;
      const hitBadge = v.total_keyword_count > 0
        ? `命中率 ${Math.round(v.keyword_hit_rate)}% (${v.matched_keyword_count}/${v.total_keyword_count})`
        : `${Math.round(v.fuzzy_score)} 分`;
      const thumbHtml = v.thumb_url
        ? `<img src="${escapeHtml(v.thumb_url)}" alt="缩略图" loading="lazy" referrerpolicy="no-referrer" onerror="this.parentElement.innerHTML='<div class=\\'thumb-placeholder\\'><span>🎬</span><div>@${escapeHtml(v.channel_username)}</div></div><div class=\\'play-fab\\'>▶</div>'" />`
        : `<div class="thumb-placeholder"><span>🎬</span><div>@${escapeHtml(v.channel_username)}</div></div>`;

      const reasonsHtml = (v.matched_reasons || [])
        .map((r) => `<span class="reason-pill">${escapeHtml(r)}</span>`)
        .join('');

      return `
        <article class="video-card glass-card">
          <div class="thumb-wrap playable play-video-trigger"
               data-ch="${escapeHtml(v.channel_username)}"
               data-mid="${v.message_id}"
               data-title="${escapeHtml(titleText.slice(0, 80))}"
               data-sub="${escapeHtml((v.channel_title || '@' + v.channel_username) + (resLbl ? ' · ' + resLbl : '') + (dur ? ' · ' + dur : ''))}"
               data-stream="${escapeHtml(v.stream_url || ('/api/video/stream/' + v.channel_username + '/' + v.message_id))}"
               data-web="${escapeHtml(v.web_url)}"
               data-tg="${escapeHtml(v.tg_deep_link)}">
            ${thumbHtml}
            <div class="play-fab" title="直接播放原视频">▶</div>
            <span class="badge-tl">${escapeHtml(hitBadge)}</span>
            <span class="badge-tr">${escapeHtml(sourceLabel(v.source))}</span>
            ${resLbl ? `<span class="badge-bl">${escapeHtml(resLbl)}</span>` : ''}
            ${dur ? `<span class="badge-br">${escapeHtml(dur)}</span>` : ''}
          </div>
          <div class="card-body">
            ${reasonsHtml ? `<div class="reason-row">${reasonsHtml}</div>` : ''}
            <p class="video-caption">${highlightText(titleText, v.matched_terms)}</p>
            ${v.file_name ? `<div class="video-filename">📁 ${highlightText(v.file_name, v.matched_terms)}</div>` : ''}
            <div class="video-meta-line">
              <span>📺 ${escapeHtml(v.channel_title || '@' + v.channel_username)}</span>
              ${sz ? `<span>💾 ${escapeHtml(sz)}</span>` : ''}
              ${dateStr ? `<span>🕒 ${escapeHtml(dateStr)}</span>` : ''}
              ${v.views ? `<span>👁 ${v.views.toLocaleString()}</span>` : ''}
            </div>
            <div class="card-actions">
              <button type="button" class="btn-tg-open play-video-trigger"
                data-ch="${escapeHtml(v.channel_username)}"
                data-mid="${v.message_id}"
                data-title="${escapeHtml(titleText.slice(0, 80))}"
                data-sub="${escapeHtml((v.channel_title || '@' + v.channel_username) + (resLbl ? ' · ' + resLbl : '') + (dur ? ' · ' + dur : ''))}"
                data-stream="${escapeHtml(v.stream_url || ('/api/video/stream/' + v.channel_username + '/' + v.message_id))}"
                data-web="${escapeHtml(v.web_url)}"
                data-tg="${escapeHtml(v.tg_deep_link)}">🎬 直接播放</button>
              <a class="btn-card-sec tg-launch-link" href="${escapeHtml(v.tg_deep_link)}" data-web="${escapeHtml(v.web_url)}">原频道</a>
              <button type="button" class="btn-card-sec fwd-video-btn" data-ch="${escapeHtml(v.channel_username)}" data-mid="${v.message_id}" title="转发原视频到 Telegram 收藏夹">📥</button>
            </div>
          </div>
        </article>
      `;
    }).join('');

    grid.querySelectorAll('.play-video-trigger').forEach((el) => {
      el.addEventListener('click', () => {
        openVideoPlayer({
          channel: el.dataset.ch,
          messageId: el.dataset.mid,
          title: el.dataset.title,
          sub: el.dataset.sub,
          streamUrl: el.dataset.stream,
          webUrl: el.dataset.web,
          tgLink: el.dataset.tg,
        });
      });
    });

    grid.querySelectorAll('.tg-launch-link').forEach((link) => {
      link.addEventListener('click', (e) => {
        if (tgWebApp && tgWebApp.openTelegramLink) {
          e.preventDefault();
          tgWebApp.openTelegramLink(link.dataset.web);
        }
      });
    });

    grid.querySelectorAll('.fwd-video-btn').forEach((btn) => {
      btn.addEventListener('click', () => forwardVideoToSaved(btn.dataset.ch, btn.dataset.mid));
    });
  }

  // --- In-App Original Video Player ---
  const playerState = { channel: '', messageId: '', webUrl: '', tgLink: '' };

  function openVideoPlayer(info) {
    playerState.channel = info.channel;
    playerState.messageId = info.messageId;
    playerState.webUrl = info.webUrl || `https://t.me/${info.channel}/${info.messageId}`;
    playerState.tgLink = info.tgLink || `tg://resolve?domain=${info.channel}&post=${info.messageId}`;

    $('playerTitle').textContent = info.title || `原视频 @${info.channel}/${info.messageId}`;
    $('playerSub').textContent = info.sub || `@${info.channel} #${info.messageId}`;
    $('playerTgLink').href = playerState.tgLink;
    $('playerFallbackLink').href = playerState.webUrl;
    $('playerFallbackMsg').classList.add('hidden');

    const videoEl = $('nativeVideoEl');
    videoEl.classList.remove('hidden');
    videoEl.src = info.streamUrl || `/api/video/stream/${info.channel}/${info.messageId}`;
    videoEl.onerror = () => {
      videoEl.classList.add('hidden');
      $('playerFallbackMsg').classList.remove('hidden');
    };
    $('videoPlayerModal').classList.remove('hidden');
    videoEl.play().catch(() => {});
  }

  function closeVideoPlayer() {
    const videoEl = $('nativeVideoEl');
    videoEl.pause();
    videoEl.removeAttribute('src');
    videoEl.load();
    $('videoPlayerModal').classList.add('hidden');
  }

  $('closePlayerBtn').addEventListener('click', closeVideoPlayer);
  $('videoPlayerModal').addEventListener('click', (e) => {
    if (e.target === $('videoPlayerModal')) closeVideoPlayer();
  });

  $('playerTgLink').addEventListener('click', (e) => {
    if (tgWebApp && tgWebApp.openTelegramLink && playerState.webUrl) {
      e.preventDefault();
      tgWebApp.openTelegramLink(playerState.webUrl);
    }
  });

  $('playerCopyBtn').addEventListener('click', async () => {
    try { await navigator.clipboard.writeText(playerState.webUrl); showToast('已复制原视频链接'); } catch { showToast(playerState.webUrl); }
  });

  async function forwardVideoToSaved(ch, mid) {
    try {
      const res = await api(`/api/video/forward/${encodeURIComponent(ch)}/${encodeURIComponent(mid)}`, { method: 'POST' });
      showToast(`✅ ${res.message}`, 3200);
    } catch (err) {
      showToast(`⚠️ ${err.message}`, 3500);
    }
  }

  $('playerForwardBtn').addEventListener('click', () => {
    if (playerState.channel && playerState.messageId) {
      forwardVideoToSaved(playerState.channel, playerState.messageId);
    }
  });

  $('searchForm').addEventListener('submit', (e) => {
    e.preventDefault();
    runSearch();
  });

  $('browseLocalBtn').addEventListener('click', () => {
    state.mode = 'local_only';
    document.querySelectorAll('#modePills .pill').forEach((b) => b.classList.toggle('active', b.dataset.mode === 'local_only'));
    runSearch('');
  });

  async function loadHistory() {
    try {
      const items = await api('/api/history?limit=10');
      const bar = $('historyBar');
      const chips = $('historyChips');
      if (!items.length) {
        bar.classList.add('hidden');
        return;
      }
      bar.classList.remove('hidden');
      chips.innerHTML = items.map((h) =>
        `<button type="button" class="chip" data-q="${escapeHtml(h.query)}">${escapeHtml(h.query)}</button>`
      ).join('');
      chips.querySelectorAll('.chip').forEach((c) => {
        c.addEventListener('click', () => runSearch(c.dataset.q));
      });
    } catch {}
  }

  $('clearHistoryBtn').addEventListener('click', async () => {
    await api('/api/history', { method: 'DELETE' });
    $('historyBar').classList.add('hidden');
  });

  // --- Channels Tab ---
  async function loadChannels() {
    try {
      const list = await api('/api/channels');
      const container = $('channelsList');
      if (!list.length) {
        container.innerHTML = `<div class="glass-card panel-block muted">尚未添加公开频道。粘贴任意公开频道名（如 @telegram 或 t.me/xxx）即可开始沉淀视频索引。</div>`;
        return;
      }
      container.innerHTML = list.map((ch) => `
        <div class="glass-card channel-row">
          <div class="channel-info">
            <h4>
              ${ch.is_seed ? '⭐ ' : '🔎 '}
              ${escapeHtml(ch.title || '@' + ch.username)}
              <code>@${escapeHtml(ch.username)}</code>
            </h4>
            <div class="channel-meta">
              已收录 ${ch.video_count} 条视频 · ${ch.is_seed ? '种子频道' : '自动发现'} ·
              上次扫描：${ch.last_scanned_at ? formatDate(ch.last_scanned_at) : '未扫描'}
            </div>
          </div>
          <div class="channel-actions">
            <button type="button" class="btn-ghost-sm ch-search-btn" data-ch="${escapeHtml(ch.username)}">搜此频道</button>
            <button type="button" class="btn-ghost-sm ch-scan-btn" data-ch="${escapeHtml(ch.username)}">扫描</button>
            <button type="button" class="btn-ghost-sm ch-del-btn" data-ch="${escapeHtml(ch.username)}">删除</button>
          </div>
        </div>
      `).join('');

      container.querySelectorAll('.ch-search-btn').forEach((b) => {
        b.addEventListener('click', () => {
          $('fChannel').value = b.dataset.ch;
          readFilters();
          switchTab('search');
          runSearch(searchInput.value.trim());
        });
      });

      container.querySelectorAll('.ch-scan-btn').forEach((b) => {
        b.addEventListener('click', () => startScan([b.dataset.ch]));
      });

      container.querySelectorAll('.ch-del-btn').forEach((b) => {
        b.addEventListener('click', async () => {
          await api(`/api/channels/${encodeURIComponent(b.dataset.ch)}`, { method: 'DELETE' });
          showToast(`已移除 @${b.dataset.ch}`);
          loadChannels();
          loadHeaderStats();
        });
      });
    } catch (err) {
      showToast(`加载频道失败：${err.message}`);
    }
  }

  $('addChannelForm').addEventListener('submit', async (e) => {
    e.preventDefault();
    const val = $('newChannelInput').value.trim();
    if (!val) return;
    try {
      const ch = await api('/api/channels', {
        method: 'POST',
        body: JSON.stringify({ username: val, is_seed: true }),
      });
      $('newChannelInput').value = '';
      showToast(`已添加种子频道 @${ch.username}`);
      loadChannels();
      loadHeaderStats();
    } catch (err) {
      showToast(`添加失败：${err.message}`, 3200);
    }
  });

  async function startScan(usernames = []) {
    const pages = Number($('scanPagesSelect').value || 3);
    try {
      await api('/api/channels/scan', {
        method: 'POST',
        body: JSON.stringify({ usernames, pages_per_channel: pages, use_mtproto_if_available: true }),
      });
      pollScanStatus();
    } catch (err) {
      showToast(`启动扫描失败：${err.message}`);
    }
  }

  $('scanAllBtn').addEventListener('click', () => startScan([]));

  function pollScanStatus() {
    clearInterval(state.scanPoller);
    const box = $('scanProgressBox');
    box.classList.remove('hidden');

    const tick = async () => {
      try {
        const st = await api('/api/channels/scan/status');
        const pct = st.total_channels > 0 ? Math.round((st.completed_channels / st.total_channels) * 100) : 100;
        $('scanProgressFill').style.width = `${pct}%`;
        $('scanProgressCount').textContent = `${st.completed_channels}/${st.total_channels} (新增 ${st.videos_added} 条)`;
        $('scanProgressText').textContent = st.running
          ? `正在扫描 @${st.current_channel || '…'}`
          : `✅ 扫描完成！共新增 ${st.videos_added} 条公开视频`;
        if (!st.running) {
          clearInterval(state.scanPoller);
          loadChannels();
          loadHeaderStats();
        }
      } catch {
        clearInterval(state.scanPoller);
      }
    };
    tick();
    state.scanPoller = setInterval(tick, 1200);
  }

  // --- Settings Tab ---
  function synonymsToText(map) {
    return Object.entries(map || {})
      .map(([k, arr]) => `${k}: ${(arr || []).join(', ')}`)
      .join('\n');
  }

  function textToSynonyms(txt) {
    const out = {};
    for (const line of (txt || '').split('\n')) {
      const trimmed = line.trim();
      if (!trimmed || !trimmed.includes(':')) continue;
      const [k, rest] = trimmed.split(/:|：/, 2);
      const key = k.trim();
      const vals = (rest || '').split(/[,，]/).map((s) => s.trim()).filter(Boolean);
      if (key && vals.length) out[key] = vals;
    }
    return out;
  }

  function renderRemoteCard(cfg, stats) {
    const pub = stats.public_url;
    const magic = stats.magic_public_url;
    const tState = stats.tunnel_state || 'stopped';
    const banner = $('tunnelStatusBanner');

    if (tState === 'running' && pub) {
      banner.textContent = `🟢 跨网公网 HTTPS 通道运行中：手机 / iPad 用 5G 或任意 Wi-Fi 扫右侧二维码即可直连！`;
    } else if (tState === 'starting' || tState === 'downloading') {
      banner.textContent = `⏳ 正在建立 Cloudflare 加密公网通道（${tState === 'downloading' ? '下载组件中' : '分配公网 HTTPS 地址中'}）…`;
    } else if (tState === 'error') {
      banner.textContent = `❌ 公网通道异常：${stats.tunnel_error || '请检查网络或 HTTP 代理后重试'}`;
    } else {
      banner.textContent = `⚪ 跨网公网通道未启动（点击下方按钮一键生成 5G 可访问的公网 HTTPS 地址）`;
    }

    $('publicUrlText').textContent = pub || '未启动公网通道';
    $('copyPublicBtn').classList.toggle('hidden', !pub);
    $('copyMagicBtn').classList.toggle('hidden', !magic);
    $('copyPublicBtn').dataset.url = pub || '';
    $('copyMagicBtn').dataset.url = magic || '';

    $('startTunnelBtn').classList.toggle('hidden', tState === 'running');
    $('stopTunnelBtn').classList.toggle('hidden', tState !== 'running' && tState !== 'starting');

    if (stats.tailscale_url) {
      $('tailscaleRow').style.display = 'block';
      $('tailscaleUrlText').textContent = stats.tailscale_url;
    } else {
      $('tailscaleRow').style.display = 'none';
    }

    $('lanUrlText').textContent = stats.lan_url;
    $('qrImage').src = `/api/qr?target=auto&t=${Date.now()}`;
    $('qrCaption').textContent = pub ? '🌍 5G 公网免密扫码' : (stats.tailscale_url ? '🛡 Tailscale 扫码' : '🏠 局域网扫码');

    // Remote form fields
    const r = (cfg && cfg.remote) || {};
    $('cfgPasscode').value = r.access_passcode || stats.access_passcode || '';
    $('cfgAutoTunnel').checked = r.auto_start_tunnel !== false;
    $('cfgRequireRemoteAuth').checked = r.require_auth_remote !== false;
    $('cfgNotifyBotTunnel').checked = r.notify_bot_on_tunnel !== false;
    $('cfgTunnelProto').value = r.protocol || 'http2';
    $('cfgTunnelMode').value = r.tunnel_mode || 'quick';
    $('cfgNamedToken').value = r.named_tunnel_token || '';
    $('cfgNamedUrl').value = r.named_tunnel_url || '';
    toggleNamedFields();
  }

  function toggleNamedFields() {
    const isNamed = $('cfgTunnelMode').value === 'named';
    $('namedTokenWrap').classList.toggle('hidden', !isNamed);
    $('namedUrlWrap').classList.toggle('hidden', !isNamed);
  }

  $('cfgTunnelMode').addEventListener('change', toggleNamedFields);

  function applyCloudSimplification(isCloud) {
    state.cloudMode = !!isCloud;
    $('cloudSimpleCard').classList.toggle('hidden', !state.cloudMode);
    $('localOnlySettings').classList.toggle('hidden', state.cloudMode);
    $('proxyBadge').classList.toggle('hidden', state.cloudMode);
    $('settingsNavLabel').textContent = state.cloudMode ? '我的' : '设置';
  }

  function renderCloudOverview(stats, tg) {
    const url = stats.public_url || window.location.origin;
    $('cloudPermUrlText').textContent = url;
    $('copyCloudUrlBtn').dataset.url = url;
    $('cloudQrImage').src = `/api/qr?target=public&t=${Date.now()}`;

    $('cloudStatusGrid').innerHTML = `
      <div class="cloud-stat-tile"><strong>${tg.authorized ? '🟢 TG深度检索已就绪' : '🟡 公开镜像检索中'}</strong><span>${tg.authorized ? escapeHtml(tg.user_display) : '免登录公开检索模式'}</span></div>
      <div class="cloud-stat-tile"><strong>${stats.bot_running ? '🟢 私人机器人在线' : '⚪ 机器人未启用'}</strong><span>${stats.bot_webhook_mode ? '云端 Webhook 极速响应' : '轮询模式'}</span></div>
      <div class="cloud-stat-tile"><strong>🎬 ${stats.total_videos} 条视频</strong><span>已收录 ${stats.total_channels} 个公开频道</span></div>
      <div class="cloud-stat-tile"><strong>${stats.cloud_backup_enabled ? '☁️ 云端自动备份已开' : '⚡ 环境变量持久化'}</strong><span>${stats.cloud_backup_enabled ? 'HF 私有仓库同步' : 'SEED_CHANNELS 自动恢复'}</span></div>
    `;
  }

  $('copyCloudUrlBtn').addEventListener('click', async () => {
    const u = $('copyCloudUrlBtn').dataset.url || window.location.origin;
    try { await navigator.clipboard.writeText(u); showToast('已复制永久固定网址'); } catch { showToast(u); }
  });

  $('androidInstallBtn').addEventListener('click', async () => {
    if (!state.deferredInstallPrompt) return;
    state.deferredInstallPrompt.prompt();
    await state.deferredInstallPrompt.userChoice;
    state.deferredInstallPrompt = null;
    $('androidInstallBtn').classList.add('hidden');
  });

  async function loadSettings() {
    try {
      const [cfg, stats, tg] = await Promise.all([
        api('/api/config'),
        api('/api/stats'),
        api('/api/tg/status'),
      ]);
      state.lastConfig = cfg;
      applyCloudSimplification(stats.cloud_mode);

      if (stats.cloud_mode) {
        renderCloudOverview(stats, tg);
        return;
      }

      renderRemoteCard(cfg, stats);

      // Proxy
      $('cfgProxyEnabled').checked = !!cfg.proxy.enabled;
      $('cfgProxyScheme').value = cfg.proxy.scheme || 'http';
      $('cfgProxyHost').value = cfg.proxy.host || '127.0.0.1';
      $('cfgProxyPort').value = cfg.proxy.port || 7890;
      $('cfgProxyUser').value = cfg.proxy.username || '';
      $('cfgProxyPass').value = cfg.proxy.password || '';

      // Telegram
      $('cfgApiId').value = cfg.telegram.api_id || '';
      $('cfgApiHash').value = cfg.telegram.api_hash || '';
      $('cfgGlobalQuery').checked = !!cfg.telegram.enable_global_query_search;
      renderTgStatus(tg);

      // Bot
      $('cfgBotEnabled').checked = !!cfg.bot.enabled;
      $('cfgBotToken').value = cfg.bot.bot_token || '';
      $('cfgBotOwner').value = cfg.bot.owner_user_id || '';
      $('botStatusText').textContent = stats.bot_running ? '🟢 机器人运行中' : '⚪ 机器人未运行';

      // Discovery & Synonyms
      $('cfgWebDiscovery').checked = !!cfg.discovery.enable_web_discovery;
      $('cfgBraveKey').value = cfg.discovery.brave_api_key || '';
      $('cfgSynonyms').value = synonymsToText(cfg.synonyms);
    } catch (err) {
      if (!String(err.message).includes('口令')) showToast(`读取设置失败：${err.message}`);
    }
  }

  $('copyPublicBtn').addEventListener('click', async () => {
    const u = $('copyPublicBtn').dataset.url;
    if (!u) return;
    try { await navigator.clipboard.writeText(u); showToast('已复制跨网公网网址'); } catch { showToast(u); }
  });

  $('copyMagicBtn').addEventListener('click', async () => {
    const u = $('copyMagicBtn').dataset.url;
    if (!u) return;
    try { await navigator.clipboard.writeText(u); showToast('已复制一键免密直达链接（切勿发给陌生人）'); } catch { showToast(u); }
  });

  $('startTunnelBtn').addEventListener('click', async () => {
    $('tunnelStatusBanner').textContent = '⏳ 正在启动 Cloudflare 跨网公网 HTTPS 隧道，请稍候 3~10 秒…';
    $('startTunnelBtn').disabled = true;
    try {
      const st = await api('/api/tunnel/start', { method: 'POST' });
      if (st.state === 'running' && st.public_url) {
        showToast('🌍 公网 HTTPS 通道已开启！');
      } else if (st.error) {
        showToast(st.error, 4000);
      }
      await loadSettings();
      await loadHeaderStats();
    } catch (err) {
      showToast(`启动失败：${err.message}`, 3800);
    } finally {
      $('startTunnelBtn').disabled = false;
    }
  });

  $('stopTunnelBtn').addEventListener('click', async () => {
    try {
      await api('/api/tunnel/stop', { method: 'POST' });
      showToast('已停止跨网公网通道');
      await loadSettings();
      await loadHeaderStats();
    } catch (err) {
      showToast(`停止失败：${err.message}`);
    }
  });

  $('regenPasscodeBtn').addEventListener('click', async () => {
    try {
      const res = await api('/api/remote/regenerate-passcode', { method: 'POST' });
      $('cfgPasscode').value = res.access_passcode;
      showToast('已生成新口令，旧设备的远程会话已作废');
      loadSettings();
    } catch (err) {
      showToast(`重置失败：${err.message}`);
    }
  });

  $('saveRemoteBtn').addEventListener('click', async () => {
    try {
      await api('/api/config', {
        method: 'PUT',
        body: JSON.stringify({
          remote: {
            auto_start_tunnel: $('cfgAutoTunnel').checked,
            require_auth_remote: $('cfgRequireRemoteAuth').checked,
            notify_bot_on_tunnel: $('cfgNotifyBotTunnel').checked,
            access_passcode: $('cfgPasscode').value.trim(),
            protocol: $('cfgTunnelProto').value,
            tunnel_mode: $('cfgTunnelMode').value,
            named_tunnel_token: $('cfgNamedToken').value.trim(),
            named_tunnel_url: $('cfgNamedUrl').value.trim(),
          },
        }),
      });
      showToast('跨网远程设置已保存');
      loadSettings();
    } catch (err) {
      showToast(`保存失败：${err.message}`, 3200);
    }
  });

  $('tunnelBadge').addEventListener('click', () => switchTab('settings'));

  function renderTgStatus(tg) {
    const banner = $('tgStatusBanner');
    banner.textContent = tg.authorized
      ? `✅ 已登录：${tg.user_display} (ID: ${tg.user_id})`
      : `ℹ️ ${tg.message || '未登录'}`;
    $('tgLogoutBtn').classList.toggle('hidden', !tg.authorized);
    $('tgLoginWizard').classList.toggle('hidden', tg.authorized);
    state.currentUserId = tg.user_id || null;
    $('fillMyIdBtn').classList.toggle('hidden', !state.currentUserId);
  }

  $('copyLanBtn').addEventListener('click', async () => {
    const url = $('lanUrlText').textContent;
    try {
      await navigator.clipboard.writeText(url);
      showToast('已复制手机访问地址');
    } catch { showToast(url); }
  });

  $('fillMyIdBtn').addEventListener('click', () => {
    if (state.currentUserId) $('cfgBotOwner').value = String(state.currentUserId);
  });

  $('saveProxyBtn').addEventListener('click', async () => {
    try {
      await api('/api/config', {
        method: 'PUT',
        body: JSON.stringify({
          proxy: {
            enabled: $('cfgProxyEnabled').checked,
            scheme: $('cfgProxyScheme').value,
            host: $('cfgProxyHost').value.trim(),
            port: Number($('cfgProxyPort').value || 7890),
            username: $('cfgProxyUser').value.trim(),
            password: $('cfgProxyPass').value,
          },
        }),
      });
      showToast('代理配置已保存并生效');
      loadHeaderStats();
    } catch (err) {
      showToast(`保存失败：${err.message}`, 3200);
    }
  });

  $('testProxyBtn').addEventListener('click', async () => {
    const msgEl = $('proxyTestMsg');
    msgEl.className = 'inline-msg';
    msgEl.textContent = '正在测试连接 https://t.me/ …';
    msgEl.classList.remove('hidden');
    try {
      const res = await api('/api/proxy/test', {
        method: 'POST',
        body: JSON.stringify({
          enabled: $('cfgProxyEnabled').checked,
          scheme: $('cfgProxyScheme').value,
          host: $('cfgProxyHost').value.trim(),
          port: Number($('cfgProxyPort').value || 7890),
          username: $('cfgProxyUser').value.trim(),
          password: $('cfgProxyPass').value.startsWith('••••') ? '' : $('cfgProxyPass').value,
        }),
      });
      msgEl.className = `inline-msg ${res.ok ? 'ok' : 'error'}`;
      msgEl.textContent = res.ok ? `✅ ${res.message}` : `❌ ${res.message}`;
    } catch (err) {
      msgEl.className = 'inline-msg error';
      msgEl.textContent = `❌ 测试失败：${err.message}`;
    }
  });

  $('saveTgCfgBtn').addEventListener('click', async () => {
    try {
      const apiIdVal = $('cfgApiId').value.trim();
      await api('/api/config', {
        method: 'PUT',
        body: JSON.stringify({
          telegram: {
            api_id: apiIdVal ? Number(apiIdVal) : null,
            api_hash: $('cfgApiHash').value.trim(),
            enable_global_query_search: $('cfgGlobalQuery').checked,
          },
        }),
      });
      showToast('Telegram API 凭据已保存');
      const tg = await api('/api/tg/status');
      renderTgStatus(tg);
      loadHeaderStats();
    } catch (err) {
      showToast(`保存失败：${err.message}`, 3200);
    }
  });

  $('tgSendCodeBtn').addEventListener('click', async () => {
    const phone = $('tgPhoneInput').value.trim();
    const msgEl = $('tgAuthMsg');
    if (!phone) return showToast('请先输入带区号的手机号');
    msgEl.className = 'inline-msg';
    msgEl.textContent = '正在请求 Telegram 发送验证码…';
    msgEl.classList.remove('hidden');
    try {
      const res = await api('/api/tg/auth/send-code', {
        method: 'POST',
        body: JSON.stringify({ phone }),
      });
      msgEl.className = 'inline-msg ok';
      msgEl.textContent = `✅ ${res.message}`;
    } catch (err) {
      msgEl.className = 'inline-msg error';
      msgEl.textContent = `❌ ${err.message}`;
    }
  });

  $('tgVerifyBtn').addEventListener('click', async () => {
    const phone = $('tgPhoneInput').value.trim();
    const code = $('tgCodeInput').value.trim();
    const password = $('tg2faInput').value || null;
    const msgEl = $('tgAuthMsg');
    msgEl.className = 'inline-msg';
    msgEl.textContent = '正在验证登录…';
    msgEl.classList.remove('hidden');
    try {
      const res = await api('/api/tg/auth/verify', {
        method: 'POST',
        body: JSON.stringify({ phone, code, password }),
      });
      msgEl.className = 'inline-msg ok';
      msgEl.textContent = '✅ 登录成功！全网深度视频检索已解锁。';
      renderTgStatus(res);
      loadHeaderStats();
    } catch (err) {
      msgEl.className = 'inline-msg error';
      msgEl.textContent = err.message === 'NEED_2FA_PASSWORD'
        ? '🔐 该账号开启了两步验证，请在上方填入 2FA 密码后再次点击确认登录。'
        : `❌ ${err.message}`;
    }
  });

  $('tgLogoutBtn').addEventListener('click', async () => {
    await api('/api/tg/logout', { method: 'POST' });
    showToast('已退出 Telegram 账号');
    loadSettings();
    loadHeaderStats();
  });

  $('saveBotBtn').addEventListener('click', async () => {
    try {
      const ownerVal = $('cfgBotOwner').value.trim();
      await api('/api/config', {
        method: 'PUT',
        body: JSON.stringify({
          bot: {
            enabled: $('cfgBotEnabled').checked,
            bot_token: $('cfgBotToken').value.trim(),
            owner_user_id: ownerVal ? Number(ownerVal) : null,
          },
        }),
      });
      showToast('机器人配置已保存并应用');
      loadSettings();
    } catch (err) {
      showToast(`保存失败：${err.message}`);
    }
  });

  $('saveDiscoveryBtn').addEventListener('click', async () => {
    try {
      await api('/api/config', {
        method: 'PUT',
        body: JSON.stringify({
          discovery: {
            enable_web_discovery: $('cfgWebDiscovery').checked,
            brave_api_key: $('cfgBraveKey').value.trim(),
          },
          synonyms: textToSynonyms($('cfgSynonyms').value),
        }),
      });
      showToast('搜索引擎与同义词配置已保存');
    } catch (err) {
      showToast(`保存失败：${err.message}`);
    }
  });

  // --- Header Status ---
  async function loadHeaderStats() {
    try {
      const [stats, tg] = await Promise.all([api('/api/stats'), api('/api/tg/status')]);
      applyCloudSimplification(stats.cloud_mode);
      $('headerStats').textContent = `本地库 ${stats.total_videos} 视频 · ${stats.total_channels} 频道`;

      const tuBadge = $('tunnelBadge');
      if (stats.cloud_mode) {
        tuBadge.textContent = '☁️ 云端永久版';
        tuBadge.classList.add('ok');
      } else if (stats.tunnel_state === 'running' && stats.public_url) {
        tuBadge.textContent = '🌍 公网已连';
        tuBadge.classList.add('ok');
      } else if (stats.tunnel_state === 'starting' || stats.tunnel_state === 'downloading') {
        tuBadge.textContent = '⏳ 连公网中';
        tuBadge.classList.remove('ok');
      } else {
        tuBadge.textContent = '🔒 仅本机';
        tuBadge.classList.remove('ok');
      }

      const pBadge = $('proxyBadge');
      pBadge.textContent = stats.proxy_enabled ? '代理已开' : '代理关闭';
      pBadge.classList.toggle('ok', !!stats.proxy_enabled);

      const tBadge = $('tgBadge');
      tBadge.textContent = tg.authorized ? 'TG已登录' : '免登录模式';
      tBadge.classList.toggle('ok', !!tg.authorized);
    } catch {}
  }

  // Register Service Worker for PWA
  if ('serviceWorker' in navigator) {
    navigator.serviceWorker.register('/sw.js').catch(() => {});
  }

  async function bootstrapData() {
    try {
      // If opened inside Telegram Mini App on Android/iPhone/iPad, silently authenticate first!
      if (state.tgInitData) {
        try {
          await api('/api/auth/telegram', {
            method: 'POST',
            body: JSON.stringify({ init_data: state.tgInitData }),
          });
        } catch {}
      }

      const auth = await api('/api/auth/status');
      applyCloudSimplification(auth.cloud_mode);
      if (!auth.authorized) {
        const params = new URLSearchParams(window.location.search);
        showAuthGate(params.get('auth_error') ? '扫码凭证已失效（口令可能已重置），请输入最新口令解锁。' : '');
        return;
      }
      hideAuthGate();
      loadHeaderStats();
      loadHistory();

      // Deep-link playback from Telegram Bot "🎬 直接播放" button (?play=channel/msg_id)
      const params = new URLSearchParams(window.location.search);
      const playParam = params.get('play');
      if (playParam && playParam.includes('/')) {
        const [ch, mid] = playParam.split('/', 2);
        if (ch && mid) {
          openVideoPlayer({
            channel: ch,
            messageId: mid,
            title: `原视频 @${ch} #${mid}`,
            sub: `@${ch}`,
            streamUrl: `/api/video/stream/${encodeURIComponent(ch)}/${encodeURIComponent(mid)}`,
            webUrl: `https://t.me/${ch}/${mid}`,
            tgLink: `tg://resolve?domain=${ch}&post=${mid}`,
          });
        }
      }
      if (!auth.cloud_mode) {
        let polls = 0;
        const timer = setInterval(() => {
          polls++;
          loadHeaderStats();
          if (polls >= 6) clearInterval(timer);
        }, 2500);
      }
    } catch {}
  }

  // Initial load
  bootstrapData();
})();
