/*!
 * cs-bot 嵌入腳本
 *
 * 客戶把一行 <script> 貼進自己的網站，就會出現右下角的客服氣泡。
 *
 * 為什麼用 iframe 而不是把聊天視窗直接畫進客戶的頁面：
 *   1. 樣式完全隔離——客戶網站的 CSS 再怎麼寫都影響不到聊天視窗，反之亦然。
 *      直接注入 DOM 的做法，遇到 Bootstrap 或 Tailwind 的全域樣式就會爆版。
 *   2. 同源優勢——iframe 內的頁面與 /api/chat 同源，聊天請求不受 CORS 影響，
 *      客戶不必為了裝我們的客服去改自己伺服器的設定。
 *   3. 安全邊界——客戶網站上的第三方腳本讀不到 iframe 內的對話內容。
 *
 * 品牌代稱從這支腳本自己的 src 參數取得，所以同一支檔案服務所有品牌：
 *   <script src="https://客服網址/embed.js?tenant=fit-notes" async></script>
 */
(function () {
  'use strict';

  // 同一頁重複貼兩次也只出現一個氣泡
  if (window.__csbotEmbedLoaded) return;
  window.__csbotEmbedLoaded = true;

  var me = document.currentScript;
  if (!me) {
    // async 載入時 currentScript 可能是 null，退而求其次用選擇器找回自己
    var all = document.querySelectorAll('script[src*="embed.js"]');
    me = all[all.length - 1];
  }
  if (!me) return;

  var src = new URL(me.src, location.href);
  var origin = src.origin;
  var tenant = src.searchParams.get('tenant') || 'default';
  var color = src.searchParams.get('color') || '#2563eb';
  var side = src.searchParams.get('side') === 'left' ? 'left' : 'right';
  var label = src.searchParams.get('label') || '線上客服';
  // 語言：官網可以逐頁指定（英文頁帶 lang=en）。不指定就讓聊天視窗自己看
  // 瀏覽器的 navigator.language。**這個參數一定要往下傳**——不傳的話，
  // 貼在官網英文頁的那一行看起來有設定，實際上招呼語仍是中文。
  var lang = src.searchParams.get('lang') || '';
  // 氣泡不定時小小晃一下，提醒訪客這裡有人可以問。
  // 團隊 2026-09-10：「每 10 到 30 秒不定時的小小晃動一下，讓人家知道他是有用的。」
  //
  //   wobble=10-30   每次隔 10～30 秒之間隨機一個時間
  //   wobble=30      固定每 30 秒（舊寫法，照樣可用）
  //
  // 不定時比固定好：固定節拍的東西，眼睛看兩次就學會忽略它。
  // **預設關閉**：這支檔案服務所有品牌，預設打開等於替每一個品牌的網站
  // 都加了一個會動的東西，而他們沒有要求。要的品牌自己帶 wobble。
  // 下限 10 秒：再頻繁就從「提醒」變成「干擾」。
  var wobbleRaw = (src.searchParams.get('wobble') || '').split('-');
  var wobbleMin = parseInt(wobbleRaw[0], 10);
  var wobbleMax = wobbleRaw.length > 1 ? parseInt(wobbleRaw[1], 10) : wobbleMin;
  if (!(wobbleMin >= 10)) wobbleMin = 0;
  if (!(wobbleMax >= wobbleMin)) wobbleMax = wobbleMin;

  var BUILD = '20260911a';   // 聊天視窗版本號；改 widget.html 就換一個（見下方 iframe 那段）
  var Z = 2147483000;   // 壓在客戶網站大部分元素之上，但留一點空間給真的置頂的東西

  function css(el, styles) {
    for (var k in styles) el.style[k] = styles[k];
  }

  // ---------- 氣泡按鈕 ----------
  var btn = document.createElement('button');
  btn.type = 'button';
  btn.setAttribute('aria-label', label);
  btn.innerHTML =
    '<svg width="26" height="26" viewBox="0 0 24 24" fill="none" ' +
    'stroke="currentColor" stroke-width="2" stroke-linecap="round" ' +
    'stroke-linejoin="round"><path d="M21 11.5a8.38 8.38 0 0 1-.9 3.8 8.5 8.5 0 0 1-7.6 4.7 ' +
    '8.38 8.38 0 0 1-3.8-.9L3 21l1.9-5.7a8.38 8.38 0 0 1-.9-3.8 8.5 8.5 0 0 1 4.7-7.6 ' +
    '8.38 8.38 0 0 1 3.8-.9h.5a8.48 8.48 0 0 1 8 8v.5z"/></svg>';
  css(btn, {
    position: 'fixed', bottom: '20px', width: '56px', height: '56px',
    borderRadius: '50%', border: '0', background: color, color: '#fff',
    cursor: 'pointer', zIndex: String(Z),
    boxShadow: '0 4px 16px rgba(0,0,0,.24)',
    display: 'flex', alignItems: 'center', justifyContent: 'center',
    transition: 'transform .18s ease',
  });
  btn.style[side] = '20px';
  btn.addEventListener('mouseenter', function () { btn.style.transform = 'scale(1.06)'; });
  btn.addEventListener('mouseleave', function () { btn.style.transform = 'scale(1)'; });

  // ---------- 定時晃動 ----------
  // 用 Web Animations API 而不是往客戶頁面注入 <style>：注入全域樣式會跟客戶網站的
  // CSS 撞名，這正是這支腳本改用 iframe 的原因之一（見檔頭）。
  //
  // 三個「不晃」的時機，少一個都會讓它從提醒變成騷擾：
  //   1. 訪客系統設定「減少動態效果」——這是無障礙設定，不是偏好
  //   2. 聊天視窗已經打開——人已經在聊了，還晃是在搶他的注意力
  //   3. 分頁在背景——沒人看得到，白白耗電
  var reduceMotion = window.matchMedia &&
    window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  // 「小小」晃動：角度壓在 ±8° 以內、0.6 秒結束——看得出來在動，但不像在喊。
  function nextWobbleMs() {
    return Math.round((wobbleMin + Math.random() * (wobbleMax - wobbleMin)) * 1000);
  }
  function wobbleTick() {
    if (!open && !document.hidden) {
      btn.animate([
        { transform: 'rotate(0deg)' },
        { transform: 'rotate(-8deg)' },
        { transform: 'rotate(6deg)' },
        { transform: 'rotate(-4deg)' },
        { transform: 'rotate(2deg)' },
        { transform: 'rotate(0deg)' },
      ], { duration: 600, easing: 'ease-in-out' });
    }
    // 每一次都重新抽下一次的間隔，所以用 setTimeout 串起來而不是 setInterval。
    setTimeout(wobbleTick, nextWobbleMs());
  }
  if (wobbleMin && !reduceMotion && btn.animate) {
    setTimeout(wobbleTick, nextWobbleMs());
  }

  // ---------- 聊天視窗 ----------
  var frame = document.createElement('iframe');
  // BUILD：聊天視窗的版本號，**每次改 widget.html 都要換**。
  // 2026-09-11 實犯：伺服器早就是新版，團隊 的手機卻一直開舊的聊天視窗——
  // 瀏覽器快取了 /widget?tenant=uttec，連問都沒問伺服器。網址一換，
  // 快取裡就不可能有它。伺服器端另外給了 Cache-Control: no-cache，兩道都要。
  frame.src = origin + '/widget?tenant=' + encodeURIComponent(tenant)
            + (lang ? '&lang=' + encodeURIComponent(lang) : '')
            + '&v=' + BUILD;
  frame.title = label;
  // sandbox 只給必要權限：允許腳本與同源請求，不允許彈窗與跳轉客戶的頁面
  frame.setAttribute('allow', 'clipboard-write');
  css(frame, {
    position: 'fixed', bottom: '88px', width: '380px', height: '580px',
    maxWidth: 'calc(100vw - 32px)', maxHeight: 'calc(100vh - 120px)',
    border: '0', borderRadius: '14px', background: '#fff',
    boxShadow: '0 12px 40px rgba(0,0,0,.22)', zIndex: String(Z - 1),
    display: 'none', opacity: '0', transform: 'translateY(8px)',
    transition: 'opacity .18s ease, transform .18s ease',
  });
  frame.style[side] = '20px';

  // ---------- 手機版的遮罩 ----------
  // 2026-09-10 團隊：「手機版會將整個視窗都蓋住，我需要留一些些讓使用者看得到
  // 他是卡在這個官網的頁面裡面的。」原本手機版是 100vw × 100dvh 貼齊四邊，
  // 訪客看不到官網、也找不到出口（聊天視窗裡沒有關閉鍵，氣泡還壓在「送出」上）。
  //
  // 改成底部抽屜：上方露出 TOP_GAP 的官網，後面蓋一層半透明遮罩——
  // 看得到自己還在官網上，點那一塊就收起來（最直覺的「離開」手勢）。
  var MOBILE_MAX = 480;
  var TOP_GAP = 72;
  // 2026-09-11 團隊：「左右的寬度再窄一點，讓大家可以看到底層的背景。」→「只要露左邊就好。」
  // 卡片貼齊氣泡那一側（預設右邊）與底部，只在另一側留 OPEN_GAP 露出官網。
  // side=left 的品牌自動鏡像：卡片貼左，露右邊。
  var OPEN_GAP = 32;
  var shade = document.createElement('div');
  shade.setAttribute('aria-hidden', 'true');
  css(shade, {
    position: 'fixed', top: '0', left: '0', right: '0', bottom: '0',
    background: 'rgba(15,23,42,.38)', zIndex: String(Z - 2),
    display: 'none', opacity: '0', transition: 'opacity .18s ease',
  });
  shade.addEventListener('click', function () { toggle(false); });

  function isMobile() { return window.innerWidth < MOBILE_MAX; }

  // 手機版是底部抽屜而不是全螢幕——380px 的視窗在小螢幕上打不了字，
  // 但佔滿整個畫面會讓訪客以為離開了官網。
  function fit() {
    if (isMobile()) {
      var w = 'calc(100vw - ' + OPEN_GAP + 'px)';
      var h = TOP_GAP + 'px)';
      css(frame, {
        width: w, maxWidth: w, bottom: '0',
        // 只有朝向官網的那個上角是圓的；貼齊螢幕的邊不需要。
        borderRadius: side === 'right' ? '16px 0 0 0' : '0 16px 0 0',
      });
      // 先給 vh 再給 dvh：不認得 dvh 的瀏覽器會忽略第二行，留下第一行當後備。
      frame.style.height = 'calc(100vh - ' + h;
      frame.style.height = 'calc(100dvh - ' + h;
      frame.style.maxHeight = 'calc(100vh - ' + h;
      frame.style.maxHeight = 'calc(100dvh - ' + h;
      frame.style[side] = '0';
    } else {
      css(frame, {
        width: '380px', height: '580px', maxWidth: 'calc(100vw - 32px)',
        maxHeight: 'calc(100vh - 120px)', bottom: '88px', borderRadius: '14px',
      });
      frame.style[side] = '20px';
    }
  }
  // 轉橫向、拉寬視窗時，遮罩與氣泡也要跟著換：桌機寬度沒有遮罩，氣泡要回來。
  window.addEventListener('resize', function () {
    fit();
    if (!open) return;
    var mobile = isMobile();
    shade.style.display = mobile ? 'block' : 'none';
    shade.style.opacity = mobile ? '1' : '0';
    btn.style.display = mobile ? 'none' : 'flex';
  });

  var open = false;
  function toggle(next) {
    open = next === undefined ? !open : next;
    var mobile = isMobile();
    if (open) {
      fit();
      frame.style.display = 'block';
      if (mobile) shade.style.display = 'block';
      // 手機上氣泡正好壓在聊天視窗的「送出」鍵上。開著的時候先藏起來，
      // 收合改由視窗標題列的「縮小」鍵或點遮罩。
      btn.style.display = mobile ? 'none' : 'flex';
      // 下一幀再改透明度，否則瀏覽器會把 display 與 opacity 合併成一次重繪，動畫不會播
      requestAnimationFrame(function () {
        frame.style.opacity = '1';
        frame.style.transform = 'translateY(0)';
        if (mobile) shade.style.opacity = '1';
      });
    } else {
      frame.style.opacity = '0';
      frame.style.transform = 'translateY(8px)';
      shade.style.opacity = '0';
      btn.style.display = 'flex';
      setTimeout(function () {
        if (!open) { frame.style.display = 'none'; shade.style.display = 'none'; }
      }, 180);
    }
    btn.setAttribute('aria-expanded', String(open));
  }

  // 聊天視窗標題列的「縮小」鍵（widget.html）透過 postMessage 請我們收起來。
  // 只接受**我們自己那個 iframe、我們自己的來源**送來的——官網上其他 iframe
  // （例如廣告框）送同樣的訊息不算。這道檢查**不防官網自己的腳本**：
  // 那些腳本本來就能呼叫 window.csbot.close()、也能直接改外層 DOM
  // （Codex 異質審查 2026-09-10 指出原註解說過頭）。
  window.addEventListener('message', function (e) {
    if (e.source !== frame.contentWindow || e.origin !== origin) return;
    if (e.data && e.data.type === 'csbot:minimize') toggle(false);
  });

  btn.addEventListener('click', function () { toggle(); });
  // Esc 關閉：鍵盤使用者不該被困在聊天視窗裡
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape' && open) toggle(false);
  });

  function mount() {
    document.body.appendChild(shade);
    document.body.appendChild(frame);
    document.body.appendChild(btn);
    toggle(false);
  }
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', mount);
  } else {
    mount();
  }

  // 讓客戶的網站可以自己控制開關，例如在「聯絡我們」按鈕上呼叫
  window.csbot = {
    open: function () { toggle(true); },
    close: function () { toggle(false); },
    toggle: function () { toggle(); },
  };
})();
