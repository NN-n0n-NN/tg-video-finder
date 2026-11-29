(() => {
  const $ = (id) => document.getElementById(id);
  let deployPoller = null;

  function showToast(msg, ms = 2800) {
    const el = $('toast');
    el.textContent = msg;
    el.classList.remove('hidden');
    clearTimeout(el._t);
    el._t = setTimeout(() => el.classList.add('hidden'), ms);
  }

  async function api(url, options = {}) {
    const resp = await fetch(url, {
      headers: { 'Content-Type': 'application/json', ...(options.headers || {}) },
      ...options,
    });
    const text = await resp.text();
    let data = {};
    try { data = text ? JSON.parse(text) : {}; } catch { data = { detail: text }; }
    if (!resp.ok) throw new Error(data.detail || `请求失败 (${resp.status})`);
    return data;
  }

  function goStep(stepNum) {
    document.querySelectorAll('.step-tab').forEach((t) => {
      t.classList.toggle('active', Number(t.dataset.step) === stepNum);
    });
    document.querySelectorAll('.step-panel').forEach((p) => {
      p.classList.toggle('active', p.id === `step-${stepNum}`);
    });
    window.scrollTo({ top: 0, behavior: 'smooth' });
  }

  function markStepDone(stepNum) {
    const tab = document.querySelector(`.step-tab[data-step="${stepNum}"]`);
    if (tab) tab.classList.add('done');
  }

  document.querySelectorAll('.step-tab').forEach((btn) => {
    btn.addEventListener('click', () => goStep(Number(btn.dataset.step)));
  });
  document.querySelectorAll('.prev-btn').forEach((btn) => {
    btn.addEventListener('click', () => goStep(Number(btn.dataset.go)));
  });

  // --- Step 1: Auto Network Detection ---
  async function runAutoNetwork() {
    const box = $('netStatusCard');
    box.className = 'check-box loading';
    box.innerHTML = `<div class="spinner" style="margin:0 auto 10px"></div><div>正在自动识别 Windows 系统代理并测试连通性…</div>`;
    $('netMetrics').classList.add('hidden');
    try {
      const res = await api('/api/wizard/auto-network', { method: 'POST' });
      if (res.ok) {
        box.className = 'check-box ok';
        box.innerHTML = `✅ <strong>网络已自动打通！</strong><br/>${res.message}`;
        $('mProxy').textContent = `代理：${res.detected_proxy || '直连'}`;
        $('mTg').textContent = `Telegram：${res.tg_ok ? '✅ ' + res.tg_ms + 'ms' : '❌'}`;
        $('mHf').textContent = `云平台 HF：${res.hf_ok ? '✅ ' + res.hf_ms + 'ms' : '❌'}`;
        $('netMetrics').classList.remove('hidden');
        markStepDone(1);
      } else {
        box.className = 'check-box error';
        box.innerHTML = `❌ <strong>暂未检测到可用代理通道</strong><br/>${res.message}`;
      }
    } catch (err) {
      box.className = 'check-box error';
      box.textContent = `❌ 检测异常：${err.message}`;
    }
  }

  $('recheckNetBtn').addEventListener('click', runAutoNetwork);
  $('toStep2Btn').addEventListener('click', () => goStep(2));

  // --- Step 2: Telegram Login & StringSession ---
  function setMsg(elId, text, type = '') {
    const el = $(elId);
    el.className = `inline-msg ${type}`;
    el.textContent = text;
    el.classList.remove('hidden');
  }

  $('wSendCodeBtn').addEventListener('click', async () => {
    const apiId = Number($('wApiId').value.trim());
    const apiHash = $('wApiHash').value.trim();
    const phone = $('wPhone').value.trim();
    if (!apiId || !apiHash) return setMsg('wTgMsg', '⚠️ 请先填入从 my.telegram.org 复制的 api_id 和 api_hash', 'error');
    if (!phone.startsWith('+')) return setMsg('wTgMsg', '⚠️ 手机号必须带国际区号，中国大陆请填 +8613800138000', 'error');

    setMsg('wTgMsg', '⏳ 正在向您的 Telegram 发送验证码…');
    try {
      const res = await api('/api/wizard/tg/send-code', {
        method: 'POST',
        body: JSON.stringify({ api_id: apiId, api_hash: apiHash, phone }),
      });
      setMsg('wTgMsg', `✅ ${res.message}`, 'ok');
    } catch (err) {
      setMsg('wTgMsg', `❌ ${err.message}`, 'error');
    }
  });

  $('wVerifyTgBtn').addEventListener('click', async () => {
    const phone = $('wPhone').value.trim();
    const code = $('wCode').value.trim();
    const password = $('w2fa').value || null;
    if (!phone || !code) return setMsg('wTgMsg', '⚠️ 请填写手机号和 Telegram 收到的 5 位数字验证码', 'error');

    setMsg('wTgMsg', '⏳ 正在登录并生成永久云端 StringSession…');
    try {
      const res = await api('/api/wizard/tg/verify', {
        method: 'POST',
        body: JSON.stringify({ phone, code, password }),
      });
      setMsg('wTgMsg', `✅ ${res.message}`, 'ok');
      $('tgAlreadyBox').innerHTML = `✅ <strong>已绑定 Telegram 账号：${res.user_display}</strong>（ID: ${res.user_id}），永久云端登录串已保存！`;
      $('tgAlreadyBox').classList.remove('hidden');
      if (res.user_id && !$('wOwnerId').value) $('wOwnerId').value = String(res.user_id);
      markStepDone(2);
    } catch (err) {
      if (err.message === 'NEED_2FA_PASSWORD') {
        $('w2faBox').classList.remove('hidden');
        setMsg('wTgMsg', '🔐 您的账号开启了两步验证 (2FA)，请在上方第 5 格输入云密码后，再点一次「验证登录」！', 'error');
      } else {
        setMsg('wTgMsg', `❌ ${err.message}`, 'error');
      }
    }
  });

  $('skipStep2Btn').addEventListener('click', () => goStep(3));
  $('toStep3Btn').addEventListener('click', () => goStep(3));

  // --- Step 3: Bot Verify & Phone Ping ---
  $('wVerifyBotBtn').addEventListener('click', async () => {
    const botToken = $('wBotToken').value.trim();
    const ownerVal = $('wOwnerId').value.trim();
    if (!botToken) return setMsg('wBotMsg', '⚠️ 请先粘贴从 @BotFather 复制的 Bot Token', 'error');
    setMsg('wBotMsg', '⏳ 正在校验机器人 Token…');
    try {
      const res = await api('/api/wizard/bot/verify', {
        method: 'POST',
        body: JSON.stringify({
          bot_token: botToken,
          owner_user_id: ownerVal ? Number(ownerVal) : null,
        }),
      });
      setMsg('wBotMsg', `✅ ${res.message}！请确认已在手机点过机器人的「Start / 开始」，然后点「给手机发测试消息」验证！`, 'ok');
      if (res.owner_user_id) $('wOwnerId').value = String(res.owner_user_id);
      markStepDone(3);
    } catch (err) {
      setMsg('wBotMsg', `❌ ${err.message}`, 'error');
    }
  });

  $('wPingBotBtn').addEventListener('click', async () => {
    setMsg('wBotMsg', '⏳ 正在向您的手机 Telegram 发送测试消息…');
    try {
      const res = await api('/api/wizard/bot/ping', { method: 'POST' });
      setMsg('wBotMsg', `✅ ${res.message}`, 'ok');
      markStepDone(3);
    } catch (err) {
      setMsg('wBotMsg', `❌ ${err.message}`, 'error');
    }
  });

  $('toStep4Btn').addEventListener('click', () => goStep(4));

  // --- Step 4: One-Click Hugging Face Spaces Deploy ---
  function renderDeploySteps(st) {
    const box = $('deployStepsBox');
    if (!st.steps || !st.steps.length) return;
    box.classList.remove('hidden');
    const icons = { pending: '⏳', running: '🔄', done: '✅', error: '❌' };
    box.innerHTML = st.steps.map((s) => `
      <div class="d-step ${s.status}">
        <span>${icons[s.status] || '⏳'}</span>
        <div>
          <div><strong>${s.label}</strong></div>
          ${s.detail ? `<div class="d-step-detail">${s.detail}</div>` : ''}
        </div>
      </div>
    `).join('');
  }

  function showSuccessView(st) {
    $('deploySetupGrid').classList.add('hidden');
    const card = $('deploySuccessCard');
    card.classList.remove('hidden');
    $('finalPermUrl').textContent = st.permanent_url;
    $('openFinalUrlBtn').href = st.permanent_url;
    $('finalPasscode').textContent = st.passcode;
    $('finalQrImg').src = `/api/qr?url=${encodeURIComponent(st.permanent_url)}`;
    if (st.bot_username) {
      $('finalBotRow').classList.remove('hidden');
      $('openFinalBotBtn').href = `https://t.me/${st.bot_username}`;
      $('openFinalBotBtn').textContent = `✈️ 在 Telegram 打开 @${st.bot_username}`;
    } else {
      $('finalBotRow').classList.add('hidden');
    }
    markStepDone(4);
  }

  $('copyFinalUrlBtn').addEventListener('click', async () => {
    const u = $('finalPermUrl').textContent;
    try { await navigator.clipboard.writeText(u); showToast('已复制永久固定网址'); } catch { showToast(u); }
  });

  $('copyFinalPassBtn').addEventListener('click', async () => {
    const p = $('finalPasscode').textContent;
    try { await navigator.clipboard.writeText(p); showToast('已复制浏览器访问口令'); } catch { showToast(p); }
  });

  function pollDeployStatus() {
    clearInterval(deployPoller);
    const tick = async () => {
      try {
        const st = await api('/api/wizard/deploy/status');
        renderDeploySteps(st);
        if (st.error) {
          setMsg('wDeployErr', `❌ ${st.error}`, 'error');
        }
        if (!st.running && st.finished) {
          clearInterval(deployPoller);
          $('wDeployBtn').disabled = false;
          $('wDeployBtn').textContent = '🚀 一键全自动部署到永久云端';
          if (st.success && st.permanent_url) {
            showSuccessView(st);
          }
        }
      } catch {
        clearInterval(deployPoller);
      }
    };
    tick();
    deployPoller = setInterval(tick, 2000);
  }

  $('wDeployBtn').addEventListener('click', async () => {
    const hfToken = $('wHfToken').value.trim();
    const spaceName = $('wSpaceName').value.trim() || 'tg-video-finder';
    const passcode = $('wPasscode').value.trim();
    const seedChannels = $('wSeeds').value.trim();
    $('wDeployErr').classList.add('hidden');

    if (!hfToken.startsWith('hf_')) {
      return setMsg('wDeployErr', '⚠️ 请先粘贴以 hf_ 开头的 Hugging Face Write Token（点左侧蓝色按钮 10 秒创建）', 'error');
    }

    $('wDeployBtn').disabled = true;
    $('wDeployBtn').textContent = '⏳ 正在全自动部署上云，请稍候…';
    try {
      const st = await api('/api/wizard/deploy/hf', {
        method: 'POST',
        body: JSON.stringify({
          hf_token: hfToken,
          space_name: spaceName,
          passcode,
          seed_channels: seedChannels,
        }),
      });
      renderDeploySteps(st);
      pollDeployStatus();
    } catch (err) {
      $('wDeployBtn').disabled = false;
      $('wDeployBtn').textContent = '🚀 一键全自动部署到永久云端';
      setMsg('wDeployErr', `❌ ${err.message}`, 'error');
    }
  });

  // --- Bootstrap Saved State & Auto-Run Step 1 ---
  async function initWizard() {
    try {
      const st = await api('/api/wizard/state');
      if (st.api_id) $('wApiId').value = String(st.api_id);
      if (st.owner_user_id) $('wOwnerId').value = String(st.owner_user_id);
      if (st.access_passcode) $('wPasscode').value = st.access_passcode;
      if (st.seed_channels) $('wSeeds').value = st.seed_channels;

      if (st.tg_authorized && st.has_string_session) {
        $('tgAlreadyBox').innerHTML = `✅ <strong>已绑定 Telegram 账号：${st.tg_user_display || '已登录'}</strong>，永久云端登录串已就绪！可直接点下一步。`;
        $('tgAlreadyBox').classList.remove('hidden');
        markStepDone(2);
      }
      if (st.has_bot_token) {
        markStepDone(3);
      }
      if (st.deploy && st.deploy.running) {
        goStep(4);
        pollDeployStatus();
      } else if (st.deploy && st.deploy.success && st.deploy.permanent_url) {
        showSuccessView(st.deploy);
      }
    } catch {}
    runAutoNetwork();
  }

  initWizard();
})();
